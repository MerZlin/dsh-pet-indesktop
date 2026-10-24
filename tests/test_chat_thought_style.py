# -*- coding: utf-8 -*-
"""人设化思维链呈现（4.5.0 漏排任务，分支 `feat/45-persona-thought`）。

口径：**同一次请求内塑造真实思维链的呈现**——不新增字段、不做 sentinel 解析、
不改流式协议、不新增任何 LLM 调用。思考内容仍然来自 provider 的 `reasoning_content`，
人设只作用在「模型用什么口吻去思考」这一条系统提示上。

钉住这些事：

- `pet/chat/thought_style.py` 是纯文本、零 Qt / 零磁盘 / 零网络的模块：两个模式各
  一段口吻约束，**一句台词都不写死**；角色扮演段不带大肥鱼，agent 段带社区共识锚点
  与安全边界；单段 ≤420 字；
- `PromptBuilder.build_messages(..., thought_style=None)`：只在显式传 `roleplay` /
  `agent` 时追加，位置在**扮演状态之后、记忆之前**，时间块仍是最后一段；不传/传
  未知模式时输出与旧行为**逐字节**相同；
- planner prompt 与工具 schema 一个字都不进（场景/扮演/口吻都不进工具面）；
- 三个聊天面（现代窗 / 经典窗 / 快捷气泡）同一个口径：扮演开 → `roleplay`，
  否则 → `agent`（personal agent 默认人设）；一面只发一次请求；
- 折叠面板标题按模式动态化；
- （第二轮 P2）口吻段**条件式**：只说"如果有独立的思考/推理通道"，不承诺用户一定看见、
  不把心声写进正式回复正文；两段隐私禁令对称；固定意象不是每轮口头禅；`roleplay` 口吻
  与扮演引导共用门槛（空人设下都不注入，也不改注入 `agent`）；
- （第二轮 P2）思考正文的**唯一硬闸**在 `activity_view.safe_reasoning`：整段命中高置信
  凭据形态时上屏与落盘都换成固定提示，普通思考逐字不变（包括落盘进会话文件的那份）。
"""

from __future__ import annotations

import ast
import json
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtWidgets import QApplication

from pet.chat.models import ChatMessage, ChatSettings
from pet.chat.prompt import ROLEPLAY_GUIDE, PromptBuilder
from pet.chat.roleplay_state import STATE_HEADER, next_state
from pet.chat.thought_style import (
    AGENT,
    ROLEPLAY,
    STYLE_MAX_CHARS,
    THOUGHT_STYLE_AGENT,
    THOUGHT_STYLE_ROLEPLAY,
    thought_label,
    thought_mode,
    thought_style,
)

SCENE = "雨夜的便利店，灯管忽明忽暗。"
CAST = "店员阿澈：总在擦同一个杯子。"
NOW = datetime.fromisoformat("2026-10-24T12:00:00+08:00")

#: 默认（不传 `thought_style`）时 system 的**逐字节**基线，取自改动前的实现：
#: 人设一段 + 末尾时间块（空历史 ⇒ 没有"距上条消息"那句）。
LEGACY_SYSTEM = (
    "你是一只可爱的桌面宠物，请用自然、友善的中文和用户交流。\n\n"
    "【时间信息】当前时间：2026-10-24 周六 12:00。对话记录中用户消息开头的「[日期 时间]」"
    "是系统自动附加的发送时间，用来帮助你感知时间的流逝（例如隔了多久没聊、现在是白天还是"
    "深夜、日期是否变了），回复时自然地体现即可；不要在回复中复述或模仿这种时间标记。"
)

MODULE = Path(__file__).resolve().parents[1] / "pet" / "chat" / "thought_style.py"


def _qapp():
    return QApplication.instance() or QApplication([])


def _settle_title(bubble, needle: str, timeout: float = 3.0) -> str:
    """等折叠标题刷新：`ThinkingPanel` 的刷新是 80ms 合并定时器（不是同步赋值）。

    用真实事件循环 + 宽预算轮询（仓库纪律：不靠固定 sleep 猜时序），超时返回最后一次
    读到的标题，让断言自己给出诊断。
    """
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


# ---------------------------------------------------------------- 1. 纯文本层
def test_thought_style_module_imports_nothing_but_the_future():
    """零 Qt / 零磁盘 / 零网络：这个模块只产出字符串，不可能多打一次模型。"""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"__future__"}, f"thought_style 只许纯文本，实际 import：{imported}"


def test_only_explicit_modes_are_opt_in():
    """不传/传空/传未知模式 → 空串（一个字节都不加）；大小写与空白容忍。"""
    assert thought_style(None) == ""
    assert thought_style("") == ""
    assert thought_style("   ") == ""
    assert thought_style("public_thought") == ""
    assert thought_style("roleplay") == THOUGHT_STYLE_ROLEPLAY
    assert thought_style(" RolePlay ") == THOUGHT_STYLE_ROLEPLAY
    assert thought_style("AGENT") == THOUGHT_STYLE_AGENT


def test_roleplay_style_follows_the_current_card_and_never_borrows_feida_yu():
    """扮演卡自己的角色说话：不写死大肥鱼口吻，也不抄场景卡/人物卡/用户记忆。"""
    text = THOUGHT_STYLE_ROLEPLAY
    assert "大肥鱼" not in text, "扮演段不许把大肥鱼的口吻塞进用户自己的角色"
    for trait in ("白饭", "摸鱼", "傲娇"):
        assert trait not in text
    # 跟着当前角色 + 不抄卡 + 事实优先
    assert "当前角色" in text
    assert "场景卡" in text and "系统提示" in text
    assert "不替用户做决定" in text
    assert "事实" in text and "安全" in text
    # 不是冷冰冰的任务列表
    assert "任务清单" in text and "提纲" in text
    assert SCENE not in text and CAST not in text


def test_agent_style_keeps_the_community_anchor_and_the_safety_edges():
    """agent 段：社区共识大肥鱼的角色锚点 + 安全/事实边界，且不夹带播报长度限制。"""
    text = THOUGHT_STYLE_AGENT
    assert "大肥鱼" in text and "蓝色鲸鱼娘" in text
    for trait in ("白饭", "token", "摸鱼"):
        assert trait in text
    assert "傲娇" in text and "吐槽" in text
    # 事实与安全优先：失败/拒绝/高风险先认清事实，不许卖萌盖过
    assert "失败" in text and "危险" in text
    assert "不许" in text
    # 隐私：不泄露路径/密钥/工具参数/私密正文/场景卡
    for secret in ("路径", "密钥", "工具参数", "场景卡"):
        assert secret in text
    # 不复用「≤20 字播报」的长度限制：这里要的是心里嘀咕，不是一句话播报
    assert "20 字" not in text and "不超过" not in text


def test_style_segments_stay_inside_the_character_budget():
    """两段都在字符预算内：相对 24k 历史预算是零头，且不预报 token。"""
    for text in (THOUGHT_STYLE_ROLEPLAY, THOUGHT_STYLE_AGENT):
        assert len(text) <= STYLE_MAX_CHARS
        assert len(text) / 24000 < 0.02
        assert "token 预算" not in text


def test_thought_mode_is_the_single_decision_for_the_three_surfaces():
    """扮演开 → roleplay；否则 → agent（personal agent 默认人设，不是"没有模式"）。"""
    assert thought_mode(True) == ROLEPLAY
    assert thought_mode(False) == AGENT
    assert thought_mode(0) == AGENT


# ---------------------------------------------------------------- 2. 注入位置
def test_default_build_messages_is_byte_identical_to_the_old_behaviour():
    """不传 `thought_style` / 显式传 None → 与改动前逐字节相同（含不夹带口吻段）。"""
    assert _system() == LEGACY_SYSTEM
    assert _system(thought_style=None) == LEGACY_SYSTEM
    assert "大肥鱼" not in LEGACY_SYSTEM
    assert THOUGHT_STYLE_AGENT not in _system()
    assert THOUGHT_STYLE_ROLEPLAY not in _system()


def test_roleplay_mode_is_injected_after_the_state_and_before_the_memory():
    """段序：人设 → 引导/场景卡 → 状态 → **口吻** → 记忆 → … → 时间块（仍最后）。"""
    state = next_state(None, scene=SCENE, cast=CAST, anchor="m1")
    system = _system(
        roleplay_enabled=True, roleplay_scene=SCENE, roleplay_cast=CAST,
        roleplay_state=state, memory_text="用户上次说喜欢下雨。",
        thought_style=ROLEPLAY,
    )
    assert THOUGHT_STYLE_ROLEPLAY in system
    assert THOUGHT_STYLE_AGENT not in system
    assert system.index(STATE_HEADER) < system.index(THOUGHT_STYLE_ROLEPLAY)
    assert system.index(THOUGHT_STYLE_ROLEPLAY) < system.index("用户上次说喜欢下雨。")
    assert system.split("\n\n")[-1].startswith("【时间信息】"), "时间块必须仍是最后一段"


def test_agent_mode_adds_only_the_voice_and_no_roleplay_guide():
    """agent 面（干活）：不注入扮演引导/场景卡，只追加口吻段。"""
    system = _system(roleplay_enabled=False, thought_style=AGENT)
    assert THOUGHT_STYLE_AGENT in system
    assert ROLEPLAY_GUIDE not in system
    assert THOUGHT_STYLE_ROLEPLAY not in system
    assert system.split("\n\n")[-1].startswith("【时间信息】")


def test_roleplay_mode_does_not_leak_the_cards_into_the_voice():
    """口吻段本身不含场景卡/人物卡正文：卡片只在既有的扮演块里，不被复述进思考提示。"""
    system = _system(
        roleplay_enabled=True, roleplay_scene=SCENE, roleplay_cast=CAST,
        thought_style=ROLEPLAY,
    )
    segment = THOUGHT_STYLE_ROLEPLAY
    assert SCENE not in segment and CAST not in segment
    assert "阿澈" not in segment
    assert segment in system


# ---------------------------------------------------------------- 3. 工具面隔离
def test_voice_never_reaches_the_planner_or_the_tool_surface(tmp_path):
    """planner prompt 与工具 schema 一个字都不进（场景/扮演/口吻都不进工具面）。"""
    from dataclasses import asdict

    from pet.chat.agent_tools import agent_registry, build_agent_runtime, planner_prompt
    from pet.config import Config

    config = Config(tmp_path)
    config.set("chat_agent_fs_roots", str(tmp_path))
    runtime = build_agent_runtime(config, "shenshen")
    assert runtime is not None
    registry = agent_registry(runtime)
    surface = json.dumps(
        {
            "runtime": {k: str(v) for k, v in asdict(runtime).items()},
            "planner": planner_prompt(registry),
            "schemas": registry.schemas(),
        },
        ensure_ascii=False,
        default=str,
    )
    # 只钉"思考口吻"自己的文案：「大肥鱼」这三个字在**播报角色卡**里本来就合法存在
    # （`agent_progress.FEIDA_YU_STYLE` 就挂在 planner prompt 末尾），不能当泄漏标记。
    for marker in ("思考过程的口吻", "心里嘀咕完了"):
        assert marker not in surface, f"工具面出现了口吻文案：{marker}"
    assert THOUGHT_STYLE_AGENT not in surface
    assert THOUGHT_STYLE_ROLEPLAY not in surface


# ---------------------------------------------------------------- 4. 三面接线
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


def test_modern_window_passes_agent_mode_by_default(tmp_path, monkeypatch):
    """现代窗：扮演关着 = personal agent 干活 → agent 口吻，一回合只发一次请求。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    window = ChatWindow(config, "shenshen")
    monkeypatch.setattr(window.service, "send", lambda *a, **k: "r")
    seen = _capture(window.prompt_builder)
    try:
        window.input.setPlainText("你好")
        window.send_message()
        assert len(seen) == 1, "口吻呈现不许新增第二次模型调用"
        assert seen[0]["thought_style"] == AGENT
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_modern_window_passes_roleplay_mode_when_roleplay_is_on(tmp_path, monkeypatch):
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    sent: list = []
    monkeypatch.setattr(window.service, "send", lambda *a, **k: sent.append(a))
    seen = _capture(window.prompt_builder)
    try:
        window.input.setPlainText("你好")
        window.send_message()
        assert len(seen) == 1 and len(sent) == 1
        assert seen[0]["thought_style"] == ROLEPLAY
        assert THOUGHT_STYLE_ROLEPLAY in sent[0][0][0]["content"]
        assert THOUGHT_STYLE_AGENT not in sent[0][0][0]["content"]

        # 关掉扮演：同一窗口立刻回到 agent 口吻（不存在"粘住"的旧模式）
        config.set("roleplay_enabled", False)
        window.input.setPlainText("干活")
        window.send_message()
        assert seen[1]["thought_style"] == AGENT
        assert THOUGHT_STYLE_ROLEPLAY not in sent[1][0][0]["content"]
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_legacy_window_passes_the_same_modes(tmp_path, monkeypatch):
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    window = LegacyChatWindow(config, "shenshen")
    sent: list = []
    monkeypatch.setattr(window.service, "send", lambda *a, **k: sent.append(a))
    seen = _capture(window.prompt_builder)
    try:
        window._begin_generation("你好")
        assert len(seen) == 1 and len(sent) == 1
        assert seen[0]["thought_style"] == AGENT

        _enable_roleplay(config)
        window._begin_generation("演一段")
        assert seen[-1]["thought_style"] == ROLEPLAY
        assert THOUGHT_STYLE_ROLEPLAY in sent[-1][0][0]["content"]
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_quick_chat_passes_the_same_modes(tmp_path, monkeypatch):
    from pet.config import Config
    from pet.quick_chat import QuickChatBubble

    _qapp()
    config = Config(tmp_path)
    bubble = QuickChatBubble(config)
    sent: list = []
    monkeypatch.setattr(
        bubble.service, "send",
        lambda messages, provider_config, **k: sent.append((messages, provider_config)))
    seen = _capture(bubble.prompt_builder)
    try:
        bubble.input.setText("你好")
        bubble._send()
        assert len(seen) == 1 and len(sent) == 1
        assert seen[0]["thought_style"] == AGENT

        _enable_roleplay(config)
        bubble.input.setText("演一段")
        bubble._send()
        assert seen[-1]["thought_style"] == ROLEPLAY
        assert THOUGHT_STYLE_ROLEPLAY in sent[-1][0][0]["content"]
    finally:
        bubble.close()
        _qapp().processEvents()


# ---------------------------------------------------------------- 5. 面板标题
def test_thought_label_is_dynamic_per_mode():
    """roleplay / agent 各有"在想"与"想完了"两个标题；未知模式交给旧文案。"""
    assert thought_label(ROLEPLAY) == "💭 角色心里在想…"
    assert thought_label(ROLEPLAY, done=True) == "💭 心里嘀咕完了"
    assert thought_label(AGENT) == "💭 大肥鱼心里在想…"
    assert thought_label(AGENT, done=True) == "💭 嘀咕完了"
    assert thought_label(None) is None
    assert thought_label("") is None
    assert thought_label("unknown", done=True) is None


def test_thinking_panel_title_follows_the_mode_and_keeps_the_body_verbatim():
    """真气泡：标题按模式变，思考正文一个字都不改写。"""
    from pet.chat.widgets import MessageBubble

    _qapp()
    reasoning = "  这里 是模型自己的思考：\n 先看文件，再回话。  "
    bubble = MessageBubble("assistant", "", "shenshen", thought_mode=AGENT)
    try:
        bubble.append_reasoning(reasoning)
        title = _settle_title(bubble, "大肥鱼心里在想")
        assert "💭 大肥鱼心里在想…" in title
        assert "深度思考" not in title
        bubble.finish_thinking()
        assert "💭 嘀咕完了" in bubble.thinking_toggle.text()
        assert bubble.thinking_record[0] == reasoning, "思考正文必须原样保留（含空白）"
        assert bubble.thinking_body.text().strip().endswith("先看文件，再回话。")
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


def test_thinking_panel_uses_the_roleplay_titles():
    from pet.chat.widgets import MessageBubble

    _qapp()
    bubble = MessageBubble("assistant", "", "shenshen", thought_mode=ROLEPLAY)
    try:
        bubble.append_reasoning("雨声好大……")
        assert "💭 角色心里在想…" in _settle_title(bubble, "角色心里在想")
        bubble.finish_thinking()
        assert "💭 心里嘀咕完了" in bubble.thinking_toggle.text()
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


def test_bubble_without_a_mode_keeps_the_legacy_titles():
    """未传模式（历史回显 / 老调用方）：旧文案一个字节都不变。"""
    from pet.chat.widgets import MessageBubble

    _qapp()
    bubble = MessageBubble("assistant", "", "shenshen")
    try:
        bubble.append_reasoning("想想")
        assert "💭 深度思考中…" in _settle_title(bubble, "深度思考中")
        bubble.finish_thinking()
        assert "💭 已深度思考" in bubble.thinking_toggle.text()
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


def test_panel_keeps_the_search_hint_when_it_also_thought():
    """联网 + 思考：模式标题之后仍要说明搜过（信息不丢）。"""
    from pet.chat.widgets import MessageBubble

    _qapp()
    bubble = MessageBubble("assistant", "", "shenshen", thought_mode=AGENT)
    try:
        bubble.add_activity("🔍 正在搜索：天气")
        bubble.append_reasoning("查一下")
        bubble.finish_thinking()
        title = bubble.thinking_toggle.text()
        assert "💭 嘀咕完了" in title and "已联网搜索" in title
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


def test_modern_window_bubble_carries_the_turn_mode(tmp_path, monkeypatch):
    """真装配：本轮 roleplay_on 决定本轮气泡的标题（不是全局开关的缓存）。"""
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _qapp()
    config = Config(tmp_path)
    _enable_roleplay(config)
    window = ChatWindow(config, "shenshen")
    monkeypatch.setattr(window.service, "send", lambda *a, **k: "r")
    try:
        window.input.setPlainText("你好")
        window.send_message()
        window._activity(window._active_request_id, "reasoning", "这雨下得真大")
        assert "💭 角色心里在想…" in _settle_title(window._bubble, "角色心里在想")

        config.set("roleplay_enabled", False)
        window.retry_last()
        window._activity(window._active_request_id, "reasoning", "先看文件")
        assert "💭 大肥鱼心里在想…" in _settle_title(
            window._bubble, "大肥鱼心里在想")
    finally:
        window.close()
        window.deleteLater()
        _qapp().processEvents()


def test_session_restore_keeps_the_legacy_title_and_the_stored_reasoning(tmp_path):
    """重新打开会话：落盘的思考正文原样回显，标题按"未传模式"走旧文案。"""
    from pet.chat.session_store import SessionStore

    _qapp()
    store = SessionStore(tmp_path)
    session = store.create("shenshen", "p", "system")
    session.messages.append(ChatMessage("user", "第一条", message_id="m1"))
    session.messages.append(
        ChatMessage("assistant", "回复", reasoning="真正的思考正文"))
    assert store.save(session) and store.flush(timeout=20)
    reloaded = store.load(session.session_id, "shenshen")
    assert reloaded.messages[-1].reasoning == "真正的思考正文"

    from pet.chat.widgets import MessageBubble

    bubble = MessageBubble("assistant", "回复", "shenshen")
    try:
        bubble.restore_thinking(reloaded.messages[-1].reasoning)
        assert "深度思考" in bubble.thinking_toggle.text()
        assert bubble.thinking_body.text() == "真正的思考正文"
    finally:
        bubble.deleteLater()
        _qapp().processEvents()


# ---------------------------------------------------------------- 6. 兼容
def test_provider_without_reasoning_gets_no_fake_thoughts():
    """不支持 reasoning 的 provider 不新增假思维链：模块里没有任何"生成思考"的入口。"""
    forbidden = ("def synthesize", "def fake_reasoning", "def make_reasoning",
                 "def generate_reasoning")
    text = MODULE.read_text(encoding="utf-8")
    for name in forbidden:
        assert name not in text
    # 没有"模式"就不加：未知值（如 provider 自报的 auto）拿不到任何口吻段
    assert thought_style("auto") == ""


# ------------------------------------------------- 7. 口吻文案：条件式与隐私对称
def test_voice_never_promises_that_the_user_sees_the_thought():
    """思考不一定有人看：经典窗/快捷气泡没有思维链面板，reasoning 关闭或不支持
    的 provider 也不会有。所以口吻段只能对**存在的独立通道**说话，并且不许把
    心声改写进正式回复正文（那会污染用户真正读到的那一段）。
    """
    for name, text in (("roleplay", THOUGHT_STYLE_ROLEPLAY), ("agent", THOUGHT_STYLE_AGENT)):
        assert "用户会展开看到" not in text, f"{name} 段不许承诺用户一定看见思考"
        assert "用户会看到" not in text
        assert "独立" in text and "通道" in text, f"{name} 段要先说清前提"
        assert "没有独立通道" in text, f"{name} 段要给出降级口径"
        assert "正式回复正文" in text, f"{name} 段必须守住正文边界"


def test_roleplay_voice_carries_the_same_privacy_ban_as_the_agent_voice():
    """roleplay 段以前只有"不抄场景卡"，agent 段才有完整隐私禁令——两段必须对称。"""
    for secret in ("路径", "密钥", "工具参数", "私密正文", "场景卡", "系统提示"):
        for name, text in (("roleplay", THOUGHT_STYLE_ROLEPLAY),
                           ("agent", THOUGHT_STYLE_AGENT)):
            assert secret in text, f"{name} 段缺少隐私禁令：{secret}"


def test_fixed_imagery_is_not_a_per_turn_ritual():
    """固定意象（白饭/token/摸鱼）是偶尔的念想，不是每轮必念的口头禅；
    用户认真或低落时思考跟着收敛；事实/安全/红线永远压过口吻。"""
    assert "别每轮都" in THOUGHT_STYLE_AGENT
    for trait in ("白饭", "token", "摸鱼"):
        assert trait in THOUGHT_STYLE_AGENT
    for name, text in (("roleplay", THOUGHT_STYLE_ROLEPLAY), ("agent", THOUGHT_STYLE_AGENT)):
        assert "收敛" in text and "卖萌" in text, f"{name} 段缺「跟着收敛」"
        for edge in ("事实", "安全", "红线"):
            assert edge in text, f"{name} 段缺优先级约束：{edge}"


# ------------------------------------------------- 8. 空人设：口吻与引导同进同出
def _system_with(settings, **kwargs) -> str:
    return PromptBuilder().build_messages(
        settings, "cat", [], "你好", now=NOW, **kwargs)[0]["content"]


def test_roleplay_voice_and_the_play_guide_share_one_gate():
    """清空 System Prompt：扮演引导按门槛不注入，口吻段也必须一起消失。

    门槛就是引导那一条（`roleplay_enabled and 有效 system prompt 非空`）。没有身份的
    扮演没有意义，留着口吻段等于把"当前角色的内心独白"硬塞进一条空人设。门槛不满足时
    **不**自动换成 agent 段——那是在空人设上强行套大肥鱼，同样是注入。
    """
    blank = ChatSettings()
    blank.default_system_prompt = "   "
    system = _system_with(
        blank, roleplay_enabled=True, roleplay_scene=SCENE, roleplay_cast=CAST,
        thought_style=ROLEPLAY)
    assert ROLEPLAY_GUIDE not in system
    assert THOUGHT_STYLE_ROLEPLAY not in system
    assert THOUGHT_STYLE_AGENT not in system, "门槛不满足时不许自动改成 agent 口吻"

    # agent 段不看这个门槛：空人设下干活口吻照旧（它不依赖任何人设）
    agent_system = _system_with(blank, roleplay_enabled=False, thought_style=AGENT)
    assert THOUGHT_STYLE_AGENT in agent_system

    # 门槛满足时两段一起回来：引导与口吻同进同出
    full = _system_with(
        ChatSettings(), roleplay_enabled=True, roleplay_scene=SCENE,
        roleplay_cast=CAST, thought_style=ROLEPLAY)
    assert ROLEPLAY_GUIDE in full and THOUGHT_STYLE_ROLEPLAY in full


# ------------------------------------------------- 9. 思考出口的凭据硬闸
def _pump_until(predicate, timeout: float = 3.0) -> bool:
    """等面板刷新（80ms 合并定时器）：真实事件循环 + 宽预算轮询，不赌固定 sleep。"""
    app = _qapp()
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    return bool(predicate())


def test_a_credential_in_the_reasoning_is_hidden_on_screen_and_on_disk():
    """fail-closed：整段思考命中凭据形态 → 上屏与落盘都是固定提示，原文一个字不留。

    检测吃的是**累计全文**（这里把密钥拆成两个 chunk 喂进去），不是单个流式增量——
    否则跨 chunk 拼出来的密钥会从缝里漏过去。
    """
    from pet.chat.activity_view import THOUGHT_CREDENTIAL_REDACTED
    from pet.chat.widgets import MessageBubble

    _qapp()
    secret = "sk-ant-api03-QWERTYuiop1234567890asdf"
    bubble = MessageBubble("assistant", "", "shenshen", thought_mode=AGENT)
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
    bubble = MessageBubble("assistant", "", "shenshen", thought_mode=AGENT)
    try:
        bubble.append_reasoning(reasoning)
        assert bubble.thinking_record[0] == reasoning
        assert _pump_until(lambda: reasoning.strip() in bubble.thinking_body.text())
        assert "已隐去" not in bubble.thinking_body.text()
    finally:
        bubble.deleteLater()
        _qapp().processEvents()
