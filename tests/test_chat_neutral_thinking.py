# -*- coding: utf-8 -*-
"""思维链撤回人设塑形后的中性呈现（4.5.0 撤回，分支 `fix/45-neutral-thinking`）。

产品口径（`肥鱼Agent-4.5.0规划.md` §1.4）：思考只展示 provider 返回的**原始
reasoning**，不做口吻塑形、不改写、不总结、不新增第二次模型调用；三个聊天面的
payload 里不许出现任何人设化思考提示；标题统一是中性文案。

本文件钉住六件事（原 `tests/test_chat_thought_style.py` 的凭据闸与"普通思考不被误伤"
用例在这里续存，去掉了 `thought_mode` 参数）：

1. 机制退场：`pet/chat/thought_style.py` 不存在、`pet/` 里没有任何模块 import 它，
   `build_messages` 不再接受 `thought_style=`（传了是 ``TypeError``，不是静默忽略）；
2. 三个聊天面（现代窗 / 经典窗 / 快捷气泡）真装配：payload 的 system 里没有人设思考段，
   扮演开/关都不注入；一面只发**一次**请求；
3. 标题中性：「思考中…」→「思考过程」，联网+思考仍说明搜过；
4. 原始 reasoning 逐字保留：上屏、落盘、重新打开会话回显都逐字相同（含空白）；
5. 空 reasoning 不伪造：没有 reasoning 时面板保持隐藏，一个字节都不造；
6. 凭据硬闸仍在：`activity_view.safe_reasoning` 对整段思考跑 `credential_kind`，
   命中即上屏与落盘都换成固定提示；普通思考不被误伤。
"""

from __future__ import annotations

import ast
import importlib
import inspect
import time
from datetime import datetime
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from tests.helpers.chat_transport import record_requests, send_and_wait

from pet.chat.models import ChatMessage, ChatSettings
from pet.chat.prompt import ROLEPLAY_GUIDE, PromptBuilder

SCENE = "雨夜的便利店，灯管忽明忽暗。"
CAST = "店员阿澈：总在擦同一个杯子。"
NOW = datetime.fromisoformat("2026-10-24T12:00:00+08:00")

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "pet" / "chat" / "thought_style.py"

#: 撤回后**不许再出现**的人设化思考痕迹（提示词段名与专属标题都在这里）。
STYLE_MARKERS = (
    "思考过程的口吻",
    "THOUGHT_STYLE_AGENT",
    "THOUGHT_STYLE_ROLEPLAY",
    "大肥鱼心里在想",
    "角色心里在想",
    "心里嘀咕",
    "嘀咕完了",
)

#: 默认（不传任何思考相关参数）时 system 的**逐字节**基线：人设 + 末尾时间块
#: （空历史 ⇒ 没有"距上条消息"那句）。撤回后必须与 4.4 行的旧行为逐字节相同。
LEGACY_SYSTEM = (
    "你是一只可爱的桌面宠物，请用自然、友善的中文和用户交流。\n\n"
    "【时间信息】当前时间：2026-10-24 周六 12:00。对话记录中用户消息开头的「[日期 时间]」"
    "是系统自动附加的发送时间，用来帮助你感知时间的流逝（例如隔了多久没聊、现在是白天还是"
    "深夜、日期是否变了），回复时自然地体现即可；不要在回复中复述或模仿这种时间标记。"
)


def _qapp():
    return QApplication.instance() or QApplication([])


def _pump_until(predicate, timeout: float = 3.0) -> bool:
    """等面板刷新（80ms 合并定时器）：真实事件循环 + 宽预算轮询，不赌固定 sleep。"""
    app = _qapp()
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    return bool(predicate())


def _settle_title(bubble, needle: str, timeout: float = 3.0) -> str:
    app = _qapp()
    deadline = time.monotonic() + timeout
    text = bubble.thinking_toggle.text()
    while needle not in text and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
        text = bubble.thinking_toggle.text()
    return text


def _system(**kwargs) -> str:
    return PromptBuilder().build_messages(
        ChatSettings(), "cat", [], "你好", now=NOW, **kwargs)[0]["content"]


def _assert_no_style_marker(text: str, where: str) -> None:
    for marker in STYLE_MARKERS:
        assert marker not in text, f"{where} 仍带有人设化思考痕迹：{marker}"


# ------------------------------------------------------- 1. 机制退场
def test_the_persona_thought_style_module_is_gone():
    """人设塑形的唯一实现被删除：文件不在，也不能再被 import。"""
    assert not MODULE.exists(), "pet/chat/thought_style.py 应当已被删除"
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("pet.chat.thought_style")


def test_no_production_module_imports_the_retired_thought_style():
    """`pet/` 里（含以后新增的模块）任何一处 import 都不许再指向它。

    只扫生产代码：测试里允许出现"它已经不在"的断言（本文件就是）。
    """
    offenders: list[str] = []
    for path in sorted((ROOT / "pet").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            name = ""
            if isinstance(node, ast.ImportFrom):
                name = node.module or ""
            elif isinstance(node, ast.Import):
                name = ",".join(alias.name for alias in node.names)
            if "thought_style" in name:
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} → {name}")
    assert not offenders, "仍有模块引用已撤回的 thought_style：\n" + "\n".join(offenders)


def test_build_messages_no_longer_accepts_a_thought_style_argument():
    """参数被真正删掉，而不是留着不生效：传了就 TypeError（静默忽略会把死参数藏起来）。"""
    signature = inspect.signature(PromptBuilder.build_messages)
    assert "thought_style" not in signature.parameters
    with pytest.raises(TypeError):
        PromptBuilder().build_messages(
            ChatSettings(), "cat", [], "你好", now=NOW, thought_style="agent")


def test_default_system_is_byte_identical_and_carries_no_thought_style_segment():
    """扮演开/关、有无记忆，system 都不夹带人设思考段；默认值逐字节等于旧行为。"""
    assert _system() == LEGACY_SYSTEM
    _assert_no_style_marker(_system(roleplay_enabled=True), "扮演开 system")
    _assert_no_style_marker(
        _system(roleplay_enabled=False, memory_text="用户上次说喜欢下雨。"), "干活 system")
    # 扮演引导本身照旧（它与人设思考段是两件事，撤回的不许连带砍掉）
    assert ROLEPLAY_GUIDE in _system(
        roleplay_enabled=True, roleplay_scene=SCENE, roleplay_cast=CAST)
    assert _system(roleplay_enabled=True).split("\n\n")[-1].startswith("【时间信息】")


# ------------------------------------------------------- 2. 三面 payload
def _capture(builder):
    """把真 `build_messages` 包一层，记录每次调用的 kwargs（仍走真实实现）。"""
    real = builder.build_messages
    seen: list[dict] = []

    def spy(*args, **kwargs):
        seen.append(kwargs)
        return real(*args, **kwargs)

    builder.build_messages = spy
    return seen


def _enable_roleplay(config) -> None:
    config.set("roleplay_enabled", True)
    config.set("roleplay_scene", SCENE)
    config.set("roleplay_cast", CAST)


def _payload_system(entry) -> str:
    """一次 `service.send(messages, config)` 调用里的 system 段。"""
    return entry[0][0]["content"]


def test_modern_window_payload_has_no_thought_style(tmp_path, monkeypatch):
    """现代窗：扮演关 / 开两种状态，system 都不带人设思考段，一回合只发一次请求。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    window = ChatWindow(config, "shenshen")
    sent: list = []
    record_requests(monkeypatch, window, lambda *args: sent.append(args))
    seen = _capture(window.prompt_builder)
    try:
        window.input.setPlainText("你好")
        send_and_wait(window, window.send_message)
        assert len(sent) == 1, "撤回不许新增或减少模型请求"
        assert "thought_style" not in seen[0]
        _assert_no_style_marker(_payload_system(sent[0]), "现代窗 system（扮演关）")

        _enable_roleplay(config)
        window.input.setPlainText("演一段")
        send_and_wait(window, window.send_message)
        assert len(sent) == 2
        assert "thought_style" not in seen[1]
        _assert_no_style_marker(_payload_system(sent[1]), "现代窗 system（扮演开）")
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_legacy_window_payload_has_no_thought_style(tmp_path, monkeypatch):
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    window = LegacyChatWindow(config, "shenshen")
    sent: list = []
    record_requests(monkeypatch, window, lambda *args: sent.append(args))
    seen = _capture(window.prompt_builder)
    try:
        send_and_wait(window, lambda: window._begin_generation("你好"))
        assert len(sent) == 1
        assert "thought_style" not in seen[0]
        _assert_no_style_marker(_payload_system(sent[0]), "经典窗 system（扮演关）")

        _enable_roleplay(config)
        send_and_wait(window, lambda: window._begin_generation("演一段"))
        assert len(sent) == 2
        assert "thought_style" not in seen[1]
        _assert_no_style_marker(_payload_system(sent[1]), "经典窗 system（扮演开）")
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_quick_chat_payload_has_no_thought_style(tmp_path, monkeypatch):
    from pet.config import Config
    from pet.quick_chat import QuickChatBubble

    _qapp()
    config = Config(tmp_path)
    bubble = QuickChatBubble(config)
    sent: list = []
    record_requests(monkeypatch, bubble, lambda messages, provider_config: sent.append((messages, provider_config)))
    seen = _capture(bubble.prompt_builder)
    try:
        bubble.input.setText("你好")
        send_and_wait(bubble, bubble._send)
        assert len(sent) == 1
        assert "thought_style" not in seen[0]
        _assert_no_style_marker(_payload_system(sent[0]), "快捷气泡 system（扮演关）")

        _enable_roleplay(config)
        bubble.input.setText("演一段")
        send_and_wait(bubble, bubble._send)
        assert len(sent) == 2
        assert "thought_style" not in seen[1]
        _assert_no_style_marker(_payload_system(sent[1]), "快捷气泡 system（扮演开）")
    finally:
        bubble.close()
        _qapp().processEvents()


# ------------------------------------------------------- 3. 中性标题
def test_thinking_titles_are_neutral_and_not_persona_flavoured():
    """「思考中…」/「思考过程」：标题只报状态与字数，不塑造口吻。"""
    from pet.chat.widgets import MessageBubble

    _qapp()
    bubble = MessageBubble("assistant", "", "shenshen")
    try:
        bubble.append_reasoning("先看文件，再回话。")
        title = _settle_title(bubble, "思考中")
        assert "思考中…" in title
        _assert_no_style_marker(title, "思考面板标题（进行中）")
        bubble.finish_thinking()
        done = bubble.thinking_toggle.text()
        assert "思考过程" in done
        _assert_no_style_marker(done, "思考面板标题（已想完）")
        # 旧的「深度思考」文案也不再是标题：统一成中性文案
        assert "深度思考" not in done
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


def test_thinking_panel_keeps_the_search_hint_after_the_retraction():
    """联网 + 思考：中性标题之后仍要说明搜过（信息不丢）。"""
    from pet.chat.widgets import MessageBubble

    _qapp()
    bubble = MessageBubble("assistant", "", "shenshen")
    try:
        bubble.add_activity("🔍 正在搜索：天气")
        bubble.append_reasoning("查一下")
        bubble.finish_thinking()
        title = bubble.thinking_toggle.text()
        assert "思考过程" in title and "已联网搜索" in title
        _assert_no_style_marker(title, "联网+思考标题")
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


def test_execution_progress_titles_are_untouched_by_the_retraction():
    """撤的是思考标题，不是真实的工具/联网执行状态：它们照旧按事件显示。"""
    from pet.chat.widgets import MessageBubble

    _qapp()
    bubble = MessageBubble("assistant", "", "shenshen")
    try:
        bubble.add_activity("🛠 正在写入 notes.txt")
        assert "工具调用中" in _settle_title(bubble, "工具调用中")
        bubble.finish_thinking()
        assert "已调用工具" in bubble.thinking_toggle.text()
    finally:
        bubble.deleteLater()
        _qapp().processEvents()

    bubble = MessageBubble("assistant", "", "shenshen")
    try:
        bubble.add_activity("🔍 正在搜索：天气")
        assert "联网检索中" in _settle_title(bubble, "联网检索中")
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


# ------------------------------------------------------- 4. 原始 reasoning 逐字保留
def test_reasoning_is_kept_verbatim_on_screen_on_disk_and_after_reopen(tmp_path):
    """逐字保留（含空白与换行）：上屏 / 落盘 / 重新打开会话回显都一个字都不改。"""
    from pet.chat.session_store import SessionStore
    from pet.chat.widgets import MessageBubble

    _qapp()
    reasoning = "  这里 是模型自己的思考：\n 先看文件，再回话。  "
    bubble = MessageBubble("assistant", "回复", "shenshen")
    try:
        bubble.append_reasoning(reasoning)
        assert bubble.thinking_record[0] == reasoning
        assert _pump_until(
            lambda: reasoning.strip() in bubble.thinking_body.text())
        bubble.finish_thinking()
        # 面板上屏的那份是 strip 后的展示，落盘的是原文
        assert bubble.thinking_body.text().strip().endswith("先看文件，再回话。")
    finally:
        bubble.deleteLater()
        _qapp().processEvents()

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "第一条", message_id="m1"))
    session.messages.append(
        ChatMessage("assistant", "回复", reasoning=reasoning))
    assert store.save(session) and store.flush(timeout=20)
    reloaded = store.load(session.session_id, "shenshen")
    assert reloaded.messages[-1].reasoning == reasoning

    restored = MessageBubble("assistant", "回复", "shenshen")
    try:
        restored.restore_thinking(reloaded.messages[-1].reasoning)
        assert "思考过程" in restored.thinking_toggle.text()
        # 落盘/回显的那一份逐字（含首尾空白），只有上屏文本按既有口径 strip 展示
        assert restored.thinking_record[0] == reasoning
        assert restored.thinking_body.text() == reasoning.strip()
    finally:
        restored.deleteLater()
        _qapp().processEvents()


# ------------------------------------------------------- 5. 空 reasoning 不伪造
def test_empty_reasoning_is_never_fabricated():
    """没有 reasoning（思考关 / provider 不支持）：面板保持隐藏，一个字节都不造。"""
    from pet.chat.widgets import MessageBubble

    _qapp()
    bubble = MessageBubble("assistant", "", "shenshen")
    try:
        assert bubble.thinking_toggle.isHidden()
        assert not bubble.thinking_record[0]
        assert bubble.thinking_body.text() == ""
        bubble.finish_thinking()
        _qapp().processEvents()
        assert bubble.thinking_toggle.isHidden(), "没思考过就不许出现思考面板"
        assert not bubble.thinking_record[0]
        assert bubble.thinking_body.text() == ""
        _assert_no_style_marker(bubble.thinking_toggle.text(), "空思考标题")
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


def test_restoring_an_empty_reasoning_keeps_the_panel_hidden():
    from pet.chat.widgets import MessageBubble

    _qapp()
    bubble = MessageBubble("assistant", "回复", "shenshen")
    try:
        bubble.restore_thinking("")
        _qapp().processEvents()
        assert bubble.thinking_toggle.isHidden() or not bubble.thinking_body.text()
        assert bubble.thinking_body.text() == ""
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


# ------------------------------------------------------- 6. 凭据硬闸仍在
def test_a_credential_in_the_reasoning_is_hidden_on_screen_and_on_disk():
    """fail-closed：整段思考命中凭据形态 → 上屏与落盘都是固定提示，原文一个字不留。

    检测吃的是**累计全文**（这里把密钥拆成两个 chunk 喂进去），不是单个流式增量——
    否则跨 chunk 拼出来的密钥会从缝里漏过去。
    """
    from pet.chat.activity_view import THOUGHT_CREDENTIAL_REDACTED
    from pet.chat.widgets import MessageBubble

    _qapp()
    secret = "sk-ant-api03-QWERTYuiop1234567890asdf"
    bubble = MessageBubble("assistant", "", "shenshen")
    try:
        bubble.append_reasoning("用户贴了个东西：sk-ant-ap")
        bubble.append_reasoning("i03-QWERTYuiop1234567890asdf，先别用它")
        assert _pump_until(
            lambda: THOUGHT_CREDENTIAL_REDACTED in bubble.thinking_body.text())
        body = bubble.thinking_body.text()
        assert body == THOUGHT_CREDENTIAL_REDACTED, "上屏必须只剩固定提示"
        for leak in (secret, "QWERTYuiop", "sk-ant"):
            assert leak not in body, f"思考面板仍在显示原文片段：{leak}"
        record, _activity = bubble.thinking_record
        assert record == THOUGHT_CREDENTIAL_REDACTED, "落盘的那份也必须是固定提示"
        assert "QWERTYuiop" not in record
        title = bubble.thinking_toggle.text()
        assert "QWERTYuiop" not in title
        # 标题的字数也只报上屏那一份：原文长度本身能反推密钥有几个字符
        assert f"（{len(THOUGHT_CREDENTIAL_REDACTED)} 字）" in title
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


def test_redacted_thought_is_what_reaches_the_session_file(tmp_path):
    """落盘出口同一条闸：会话文件里查不回原文，读回来的是固定提示。"""
    from pet.chat.activity_view import THOUGHT_CREDENTIAL_REDACTED
    from pet.chat.session_store import SessionStore
    from pet.chat.widgets import MessageBubble

    _qapp()
    token = "ghp_abcdefghijklmnopqrstuvwxyz0123"
    bubble = MessageBubble("assistant", "好的", "shenshen")
    try:
        bubble.append_reasoning(f"我看到 {token} 这个令牌了，先记下来")
        reply = ChatMessage("assistant", "好的", reasoning=bubble.thinking_record[0])
    finally:
        bubble.deleteLater()
        _qapp().processEvents()

    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "在吗", message_id="m1"))
    session.messages.append(reply)
    assert store.save(session) and store.flush(timeout=20)
    raw = store._path("shenshen", session.session_id).read_text(encoding="utf-8")
    assert token not in raw, "凭据原文不许进会话文件"
    assert THOUGHT_CREDENTIAL_REDACTED in raw
    reloaded = store.load(session.session_id, "shenshen")
    assert reloaded.messages[-1].reasoning == THOUGHT_CREDENTIAL_REDACTED


def test_ordinary_reasoning_is_not_touched_by_the_credential_gate():
    """不误伤：只是**提到** token/密码这类词的正常思考逐字保留（含空白）。"""
    from pet.chat.widgets import MessageBubble

    _qapp()
    reasoning = "先看用 token 鉴权的代码，再看看还剩多少额度。\n"
    bubble = MessageBubble("assistant", "", "shenshen")
    try:
        bubble.append_reasoning(reasoning)
        assert bubble.thinking_record[0] == reasoning
        assert _pump_until(lambda: reasoning.strip() in bubble.thinking_body.text())
        assert "已隐去" not in bubble.thinking_body.text()
    finally:
        bubble.deleteLater()
        _qapp().processEvents()
