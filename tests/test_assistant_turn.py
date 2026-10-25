# -*- coding: utf-8 -*-
"""助手回合装配（S3）。

一个"回合"= 会话 + provider + 助手 system + 记忆/摘要 + agent 运行环境。
本文件只测**装配**（`prepare_turn`，无网络、无 QThread），面板侧的流式/落盘在
`tests/test_assistant_panel.py`。

钉住的六件事：
1. 人设：空 → 内置简版；非空 → 自定义（走配置键 `assistant_persona`）；
2. 助手 payload **不读**角色人设 / 场景卡 / 扮演状态（把人设与场景设成哨兵，一个字节都不许进）；
3. 时间块必须是 system 最后一段；
4. agent 运行环境用保留命名空间（`character_id="assistant"`，记忆指向助手目录）；
5. 审计**继续共用** `chat-agent-audit.jsonl`（靠 character 字段区分，不新开文件）；
6. 摘要与历史来自助手会话（`covered` 覆盖的消息不再发给模型）。
"""

from __future__ import annotations

import json

import pytest

from pet.assistant import persona as asst_persona
from pet.assistant import prompt as asst_prompt
from pet.assistant import session as asst_session
from pet.assistant import turn as asst_turn
from pet.chat.models import ChatMessage, ChatSession
from pet.config import Config

CHAT_DEFAULT = "SENTINEL-CHAT-DEFAULT-PERSONA"
ROLEPLAY_SCENE = "SENTINEL-SCENE-海底咖啡馆"
ROLEPLAY_CAST = "SENTINEL-CAST-店员阿澈"


def _config(tmp_path):
    cfg = Config(base=tmp_path)
    # 把角色侧的一切设成哨兵：助手 payload 里一个字节都不许出现
    cfg.data["chat"]["default_system_prompt"] = CHAT_DEFAULT
    cfg.set("roleplay_enabled", True)
    cfg.set("roleplay_scene", ROLEPLAY_SCENE)
    cfg.set("roleplay_cast", ROLEPLAY_CAST)
    return cfg


def _system(plan) -> str:
    assert plan.messages[0]["role"] == "system"
    return plan.messages[0]["content"]


# ------------------------------------------------------------------ 人设
def test_empty_persona_uses_the_builtin(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="在吗")
    assert _system(plan).startswith(asst_persona.BUILTIN_ASSISTANT_PERSONA)


def test_custom_persona_comes_from_the_config_key(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("assistant_persona", "  你是我的助理，说话简短。  ")
    plan = asst_turn.prepare_turn(cfg, user_text="在吗")
    assert _system(plan).startswith("你是我的助理，说话简短。")


def test_persona_key_is_read_from_config_not_from_settings(tmp_path):
    """`chat.default_system_prompt` 里的人设不许冒充助手人设。"""
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="在吗")
    assert CHAT_DEFAULT not in _system(plan)


# ------------------------------------------------------------------ 不读角色/场景
def test_payload_never_contains_roleplay_or_character_material(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="继续")
    system = _system(plan)
    for sentinel in (ROLEPLAY_SCENE, ROLEPLAY_CAST, CHAT_DEFAULT):
        assert sentinel not in system
    for marker in ("你在和用户进行场景扮演", "【场景卡】", "在场人物", "扮演状态"):
        assert marker not in system


def test_time_block_is_the_last_system_segment(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="在吗")
    assert _system(plan).split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)


def test_safety_block_comes_after_the_persona(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("assistant_persona", "人设标记-XY")
    plan = asst_turn.prepare_turn(cfg, user_text="清空下载目录")
    system = _system(plan)
    assert system.index("人设标记-XY") < system.index(asst_prompt.SAFETY_HEAD)


# ------------------------------------------------------------------ 运行环境
def test_runtime_uses_the_assistant_namespace(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="看看我的下载")
    runtime = plan.runtime
    assert runtime is not None
    assert runtime.character_id == asst_session.character_id()
    assert runtime.memory_path == asst_session.memory_path_for(cfg)
    assert runtime.session_id == plan.session.session_id
    assert runtime.turn_uid == plan.user_message.message_id


def test_audit_keeps_the_shared_file(tmp_path):
    """S3 的决定：审计继续共用 `chat-agent-audit.jsonl`，靠 character 字段区分。"""
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="x")
    from pathlib import Path

    assert plan.runtime.audit.path == Path(cfg.dir) / "chat-agent-audit.jsonl"


def test_tools_switch_off_disables_the_runtime(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_tools", False)
    plan = asst_turn.prepare_turn(cfg, user_text="x")
    assert plan.runtime is None
    assert plan.provider_config.agent is None


def test_provider_config_is_the_active_chat_provider(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="x")
    settings = cfg.chat_settings()
    assert plan.provider_config.model == settings.active_config.model
    assert plan.provider_config.agent is plan.runtime


# ------------------------------------------------------------------ 会话与历史
def test_user_message_is_appended_with_a_turn_id(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="  帮我把截图删掉  ")
    assert plan.user_message.role == "user"
    assert plan.user_message.content == "帮我把截图删掉"
    assert plan.messages[-1] == {"role": "user", "content": "帮我把截图删掉"}


def test_display_text_keeps_attachment_names_out_of_the_model_prompt(tmp_path):
    """落盘/上屏那句与喂给模型那段可以是两句话（附件就是这么分工的）。"""
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(
        cfg,
        user_text="看下这个\n\n附件：a.txt（text/plain）\n```\nAAA\n```",
        display_text="看下这个\n\n附件：a.txt",
    )
    assert plan.user_message.content == "看下这个\n\n附件：a.txt"
    assert "AAA" in plan.messages[-1]["content"]
    # 没有图时仍是纯字符串（不把 content 变成段列表）
    assert isinstance(plan.messages[-1]["content"], str)


def test_image_payloads_become_the_existing_multi_part_content(tmp_path):
    """图片走 AI 对话同一条形状：文本段 + image_url 段（vision 既有通道）。"""
    cfg = _config(tmp_path)
    payload = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}
    plan = asst_turn.prepare_turn(
        cfg, user_text="这张图里是什么", image_payloads=[payload])
    content = plan.messages[-1]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "这张图里是什么"}
    assert content[1] is payload
    # 上屏那句不带 base64（不把图塞进会话气泡/落盘会话）
    assert plan.user_message.content == "这张图里是什么"


def test_existing_history_is_sent_with_time_stamps(tmp_path):
    cfg = _config(tmp_path)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.messages = [
        ChatMessage("user", "上一轮问题"),
        ChatMessage("assistant", "上一轮回答"),
    ]
    plan = asst_turn.prepare_turn(cfg, user_text="这一轮", session=session)
    contents = [m["content"] for m in plan.messages[1:]]
    assert contents[0].startswith("[") and contents[0].endswith("上一轮问题")
    assert contents[1] == "上一轮回答"
    assert contents[2] == "这一轮"


def test_summary_is_injected_and_covered_messages_are_dropped(tmp_path):
    cfg = _config(tmp_path)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    old = ChatMessage("user", "很久以前的旧问题")
    session.messages = [old, ChatMessage("assistant", "旧回答")]
    session.summary = {"text": "摘要：早前聊过删截图", "covered": [old.message_id]}
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)

    system = _system(plan)
    assert "摘要：早前聊过删截图" in system
    joined = json.dumps(plan.messages, ensure_ascii=False)
    assert "很久以前的旧问题" not in joined


def test_auto_compact_off_drops_the_summary_block(tmp_path):
    cfg = _config(tmp_path)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.summary = {"text": "摘要：不该出现", "covered": []}
    cfg.set("chat_auto_compact", False)
    plan = asst_turn.prepare_turn(cfg, user_text="继续", session=session)
    assert "摘要：不该出现" not in _system(plan)


def test_prepare_creates_an_assistant_session_of_the_namespace(tmp_path):
    cfg = _config(tmp_path)
    plan = asst_turn.prepare_turn(cfg, user_text="x")
    assert plan.session.character_id == asst_session.character_id()
    assert plan.session.system_prompt != CHAT_DEFAULT


# ------------------------------------------------------------------ 权限摘要
@pytest.mark.parametrize(
    "write,exec_,expected",
    [
        (False, False, "只读"),
        (True, False, "可写"),
        (True, True, "可写 · 可执行"),
        # 只开执行 = **可执行**：摘要按事实报，不许把"能跑命令"说成"只读"
        # （终审发现的显示错：write=False 时直接落到"只读"）。
        (False, True, "可执行"),
    ],
)
def test_permission_summary_reflects_the_config(tmp_path, write, exec_, expected):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", write)
    cfg.set("chat_agent_exec", exec_)
    assert asst_turn.permission_summary(cfg) == expected


def test_permission_summary_says_tools_are_off(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_tools", False)
    assert asst_turn.permission_summary(cfg) == "工具已关闭"


def test_workspace_summary_shows_the_write_root_or_readonly(tmp_path):
    cfg = _config(tmp_path)
    cfg.set("chat_agent_write_enabled", False)
    assert asst_turn.workspace_summary(cfg) == "只读（不可写）"
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(tmp_path / "ws"))
    assert asst_turn.workspace_summary(cfg).endswith("ws")
