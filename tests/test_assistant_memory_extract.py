# -*- coding: utf-8 -*-
"""助手接入档 B 静默记忆提炼（4.5.0）：会自己记住，但不污染角色、不吃工具输出。

三条不变量，全部是本刀的产品口径：

1. **只写自己的**：提炼落 `sessions[-inst]/assistant/memory.json`，角色的
   `sessions/<character>/memory.json` 一个字节都不动（读也不读）；
2. **只吃对话正文**：进提炼 prompt 的只有「用户原文 + 助手最终可见正文」——
   工具 stdout / 文件正文 / 附件 / 审计行 / 步骤播报都不进（`ChatService` 的
   hook 签名本来就只给这两个字段，本刀不额外读 `activity`）；
3. **闸门跟着模块走**：助手模块未激活则不提炼；`chat` 的默认行为逐字节不变
   （`feature_id` 默认 `"chat"`）。
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])

from pet.assistant import session as asst_session  # noqa: E402
from pet.chat import memory_extract as me  # noqa: E402
from pet.chat.memory import ChatMemory, memory_path  # noqa: E402
from pet.chat.memory_extract import schedule_extraction  # noqa: E402
from pet.config import Config  # noqa: E402

USER_TEXT = "我住在杭州，周报都放在桌面"
REPLY_TEXT = "好的，记下了。"


class _RecordingProvider:
    """记录提炼请求；`_complete_json` 返回固定 JSON（与 chat 的测试替身同款）。"""

    def __init__(self, reply: str = '[{"op":"ADD","text":"用户住在杭州"}]'):
        self.reply = reply
        self.stream_calls: list = []
        self.complete_calls: list = []

    def stream(self, messages, config, cancel, **_kw):
        self.stream_calls.append(messages)
        yield self.reply

    def _complete_json(self, payload, config, _holder):
        self.complete_calls.append(payload)
        return {"content": self.reply}


def _config(tmp_path, **overrides):
    cfg = Config(base=tmp_path)
    overrides.setdefault("chat_memory_extract_interval", 1)   # 只看每轮语义
    for key, value in overrides.items():
        cfg.set(key, value)
    return cfg


def _pump_until(predicate, budget: float = 20.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _join(timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in threading.enumerate():
        if thread.name == "chat-memory-extract" and thread.is_alive():
            thread.join(max(0.0, deadline - time.monotonic()))


@pytest.fixture(autouse=True)
def _reset_gates():
    me._last_run.clear()
    me._turn_count.clear()
    me._pending_turns.clear()
    yield
    me._last_run.clear()
    me._turn_count.clear()
    me._pending_turns.clear()


def _schedule_assistant(tmp_path, cfg, provider, **kw):
    return schedule_extraction(
        config=cfg,
        memory_path=asst_session.memory_path_for(cfg),
        user_text=kw.pop("user_text", USER_TEXT),
        reply_text=kw.pop("reply_text", REPLY_TEXT),
        provider=provider,
        provider_config=_provider_config(),
        feature_id="assistant",
        **kw,
    )


def _provider_config():
    from pet.chat.models import ProviderConfig

    return ProviderConfig("test-provider")


def _role_memory(cfg) -> ChatMemory:
    return ChatMemory(memory_path(cfg.dir, cfg.instance_id, "shenshen"))


# ------------------------------------------------------------------ feature_id 参数
def test_feature_id_defaults_to_chat(tmp_path, monkeypatch):
    """不传 `feature_id` = 旧的 chat 行为（现调用点逐字节不变）。"""
    from pet import feature_activation as fa

    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    fa.freeze_snapshot_for_tests(["weather", "todo"])          # 不含 chat
    try:
        assert schedule_extraction(
            config=cfg, memory_path=tmp_path / "m.json",
            user_text=USER_TEXT, reply_text=REPLY_TEXT,
            provider=provider, provider_config=_provider_config(),
        ) is False
    finally:
        fa.reset_snapshot_for_tests()
    _join()
    assert provider.complete_calls == []


def test_feature_id_switches_the_gate(tmp_path, monkeypatch):
    """传 `feature_id="assistant"` 就只看助手模块（chat 一起开着才算激活）。"""
    from pet import feature_activation as fa

    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    fa.freeze_snapshot_for_tests(["chat", "assistant"])
    try:
        assert _schedule_assistant(tmp_path, cfg, provider) is True
    finally:
        fa.reset_snapshot_for_tests()
    _join()
    assert len(provider.complete_calls) == 1


def test_assistant_is_blocked_when_its_hard_dependency_is_missing(tmp_path):
    """`requires=["chat"]`：只启用助手、没启用 chat 时它本来就不可用 → 不提炼。"""
    from pet import feature_activation as fa

    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    fa.freeze_snapshot_for_tests(["assistant"])
    try:
        assert _schedule_assistant(tmp_path, cfg, provider) is False
    finally:
        fa.reset_snapshot_for_tests()
    _join()
    assert provider.complete_calls == []


def test_chat_default_still_sends_when_chat_is_active(tmp_path):
    """默认参数下 chat 侧行为不变：chat 激活就照常提炼。"""
    from pet import feature_activation as fa

    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    fa.freeze_snapshot_for_tests(["chat", "assistant"])
    try:
        assert schedule_extraction(
            config=cfg, memory_path=tmp_path / "m.json",
            user_text=USER_TEXT, reply_text=REPLY_TEXT,
            provider=provider, provider_config=_provider_config(),
        ) is True
    finally:
        fa.reset_snapshot_for_tests()
    _join()
    assert len(provider.complete_calls) == 1


# ------------------------------------------------------------------ 只写自己的
def test_assistant_extraction_writes_only_the_assistant_memory(tmp_path):
    cfg = _config(tmp_path)
    _role_memory(cfg).add("角色自己的旧记忆", source="manual")
    provider = _RecordingProvider()

    assert _schedule_assistant(tmp_path, cfg, provider) is True
    _join()

    entries = asst_session.memory(cfg).load()
    assert [e["text"] for e in entries] == ["用户住在杭州"]
    assert entries[0]["source"] == "auto"
    # 角色记忆原样：条目与文本都没变
    assert [e["text"] for e in _role_memory(cfg).load()] == ["角色自己的旧记忆"]
    # 提炼 prompt 里也不许出现角色的记忆正文
    rendered = json.dumps(provider.complete_calls[0]["messages"], ensure_ascii=False)
    assert "角色自己的旧记忆" not in rendered


def test_assistant_extraction_never_creates_the_role_memory(tmp_path):
    cfg = _config(tmp_path)
    assert not (memory_path(cfg.dir, cfg.instance_id, "shenshen")).exists()
    provider = _RecordingProvider()
    assert _schedule_assistant(tmp_path, cfg, provider) is True
    _join()
    assert asst_session.memory(cfg).load()
    assert not (memory_path(cfg.dir, cfg.instance_id, "shenshen")).exists()


# ------------------------------------------------------------------ 闸门
def test_assistant_module_inactive_blocks_extraction(tmp_path):
    from pet import feature_activation as fa

    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    fa.freeze_snapshot_for_tests(["chat"])                     # chat 在、助手不在
    try:
        assert _schedule_assistant(tmp_path, cfg, provider) is False
    finally:
        fa.reset_snapshot_for_tests()
    _join()
    assert provider.complete_calls == []
    assert asst_session.memory(cfg).load() == []


@pytest.mark.parametrize(
    "overrides",
    [{"chat_memory_enabled": False}, {"chat_memory_auto_extract": False}],
)
def test_either_memory_switch_off_blocks_assistant_extraction(tmp_path, overrides):
    provider = _RecordingProvider()
    cfg = _config(tmp_path, **overrides)
    assert _schedule_assistant(tmp_path, cfg, provider) is False
    _join()
    assert provider.complete_calls == []


def test_short_user_text_is_skipped_for_the_assistant(tmp_path):
    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    assert _schedule_assistant(tmp_path, cfg, provider, user_text="嗯！") is False
    _join()
    assert provider.complete_calls == []


def test_rate_limit_applies_to_the_assistant(tmp_path, monkeypatch):
    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    assert _schedule_assistant(tmp_path, cfg, provider) is True
    _join()
    assert len(provider.complete_calls) == 1
    assert _schedule_assistant(tmp_path, cfg, provider) is False   # 30s 内
    _join()
    assert len(provider.complete_calls) == 1


def test_turn_interval_applies_to_the_assistant(tmp_path):
    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    cfg.set("chat_memory_extract_interval", 3)
    results = []
    for _ in range(6):
        me._last_run.clear()      # 只看轮次闸，不让 30s 限频掺进来（chat 自己的用例同款）
        results.append(_schedule_assistant(tmp_path, cfg, provider))
    _join()
    # 每 3 轮一次：第 3、6 轮放行
    assert results == [False, False, True, False, False, True]
    assert len(provider.complete_calls) == 2


def test_credential_shaped_user_text_is_not_written(tmp_path):
    provider = _RecordingProvider('[{"op":"ADD","text":"我的 key 是 sk-abcdefghijklmnopqrstuvwxyz012345"}]')
    cfg = _config(tmp_path)
    assert _schedule_assistant(
        tmp_path, cfg, provider,
        user_text="记一下我的 key 是 sk-abcdefghijklmnopqrstuvwxyz012345") is True
    _join()
    entries = asst_session.memory(cfg).load()
    assert all("sk-abcdefghijklmnopqrstuvwxyz012345" not in e["text"] for e in entries)
    assert entries == []


# ------------------------------------------------------------------ 只吃对话正文
def test_transcript_carries_only_user_and_reply_text(tmp_path):
    """工具输出/步骤播报不进提炼正文：hook 的签名里根本没有这些字段。"""
    provider = _RecordingProvider()
    cfg = _config(tmp_path)
    assert _schedule_assistant(
        tmp_path, cfg, provider,
        user_text=USER_TEXT,
        reply_text="读取完毕，共 3 个文件。",
    ) is True
    _join()
    rendered = json.dumps(provider.complete_calls[0]["messages"], ensure_ascii=False)
    assert USER_TEXT in rendered and "读取完毕，共 3 个文件。" in rendered
    for tool_noise in ("fs_read", "stdout", "result_chars", "正在读取"):
        assert tool_noise not in rendered


class _ExplodingProvider:
    """真 ChatService 里的失败路径：`stream` 直接抛，服务发出 `error`。"""

    def stream(self, messages, config, cancel, **_kw):
        raise RuntimeError("boom")
        yield  # pragma: no cover - 只让它是个生成器


# ------------------------------------------------------------------ 设置抽屉的说明
def test_settings_drawer_has_no_memory_surface_at_all(tmp_path):
    """助手设置页上没有记忆面：没有控件、没有卡片，也没有那句失效的引导。

    原文（A5 之前）钉的是"抽屉里一句静态说明：记忆沿用对话的开关"。A5（2026-10-29）
    选择把记忆整组从设置页撤掉（纯静默功能不在设置页露面），而那句说明指向的
    「桌面设置 → AI 与对话 → 记忆」入口早就不存在（见 `pet/chat/ai_settings_page.py`
    里的注释）。所以这里改成反向守卫：不许留下控件、卡片或那句指错路的文案。
    记忆的运行面（写盘、提炼）不在本用例范围，见本文件其它用例。
    """
    from PySide6.QtWidgets import QAbstractButton, QLabel, QWidget

    from pet.assistant.settings import AssistantSettingsDrawer

    drawer = AssistantSettingsDrawer(Config(base=tmp_path))
    try:
        # B3：高级页没有了「更多」折叠层（三组常显），所以这里不再需要先展开
        assert "assistant_memory" not in drawer.rows
        assert "记忆" not in drawer.section_titles()
        assert drawer.findChild(QWidget, "ai-settings-memory-page") is None
        texts = [control.text() for kind in (QLabel, QAbstractButton)
                 for control in drawer.findChildren(kind)]
        assert not [text for text in texts if "记忆" in text], (
            "记忆有独立的页内分类，抽屉不再重复提供入口或说明")
        assert "AI 与对话" not in "\n".join(texts), (
            "那个菜单入口已经不存在了，不许再教用户去走")
    finally:
        drawer.deleteLater()
