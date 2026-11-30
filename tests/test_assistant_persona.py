# -*- coding: utf-8 -*-
"""助手人设解析（S2）：空 → 内置简版；非空 → 自定义；`strip()` + 4000 字上限。

三条不可动摇的口径（设计稿 §6.1 / 裁决 3）：

1. **空/纯空白 → 内置简版大肥鱼助手**，永不为空（"输入框显示为空"不代表没有默认行为）；
2. **非空 → 用户填的那份**，先 `strip()` 再截到 4000 字；
3. **绝不回退**到 `chat.default_system_prompt`、角色 manifest 或任何角色文件。
"""

from __future__ import annotations

from pet.assistant import persona as asst_persona
from pet.config import Config


# ------------------------------------------------------------------ 常量
def test_builtin_persona_is_a_non_empty_constant():
    builtin = asst_persona.BUILTIN_ASSISTANT_PERSONA
    assert isinstance(builtin, str)
    assert builtin.strip()
    assert asst_persona.PERSONA_MAX_CHARS == 4000


def test_builtin_persona_carries_no_role_or_scene_material():
    """内置段是"助手"的说法，不能把角色扮演的东西抄进来。"""
    builtin = asst_persona.BUILTIN_ASSISTANT_PERSONA
    for forbidden in ("场景卡", "在场人物", "扮演", "角色扮演", "第一人称扮演"):
        assert forbidden not in builtin


# ------------------------------------------------------------------ 解析
def test_empty_persona_falls_back_to_the_builtin():
    builtin = asst_persona.BUILTIN_ASSISTANT_PERSONA
    for raw in ("", "   ", "\n\t ", None):
        assert asst_persona.resolve_persona(raw) == builtin


def test_custom_persona_is_stripped_and_used_verbatim():
    assert asst_persona.resolve_persona("  你是我的助理，说话简短。\n\n") == (
        "你是我的助理，说话简短。")


def test_custom_persona_is_capped_at_the_limit():
    raw = "长" * 5000
    resolved = asst_persona.resolve_persona(raw)
    assert len(resolved) == asst_persona.PERSONA_MAX_CHARS
    assert resolved == "长" * asst_persona.PERSONA_MAX_CHARS


def test_persona_exactly_at_the_limit_is_kept_intact():
    raw = "边" * asst_persona.PERSONA_MAX_CHARS
    assert asst_persona.resolve_persona(raw) == raw


def test_whitespace_only_after_strip_falls_back():
    assert asst_persona.resolve_persona("  \u3000  \n") == asst_persona.BUILTIN_ASSISTANT_PERSONA


def test_non_string_persona_falls_back_instead_of_raising():
    assert asst_persona.resolve_persona(123) == asst_persona.BUILTIN_ASSISTANT_PERSONA
    assert asst_persona.resolve_persona(["x"]) == asst_persona.BUILTIN_ASSISTANT_PERSONA


def test_persona_never_reads_the_chat_default_prompt(tmp_path):
    """把 AI 对话的默认人设设成一个哨兵，助手解析结果里不许出现它。"""
    cfg = Config(base=tmp_path)
    assert "chat" in cfg.data and "default_system_prompt" in cfg.data["chat"]
    cfg.data["chat"]["default_system_prompt"] = "SENTINEL-CHAT-PERSONA"
    builtin = asst_persona.BUILTIN_ASSISTANT_PERSONA

    assert "SENTINEL-CHAT-PERSONA" not in asst_persona.resolve_persona("")
    assert asst_persona.resolve_persona("") == builtin


def test_persona_limit_matches_the_config_constant():
    """纯函数层与配置层的同一个上限必须是同一个数（两份常量，本测试防漂移）。"""
    from pet import config as config_mod

    assert config_mod.ASSISTANT_PERSONA_MAX_CHARS == asst_persona.PERSONA_MAX_CHARS


# ------------------------------------------------------------------ 配置键
def test_config_defaults_the_persona_to_empty(tmp_path):
    cfg = Config(base=tmp_path)
    assert cfg.get("assistant_persona") == ""


def test_config_strips_and_caps_the_persona(tmp_path):
    cfg = Config(base=tmp_path)
    cfg.set("assistant_persona", "  自定义助手人设  ")
    assert cfg.data["assistant_persona"] == "自定义助手人设"

    cfg.set("assistant_persona", "长" * 5000)
    assert len(cfg.data["assistant_persona"]) == asst_persona.PERSONA_MAX_CHARS


def test_config_normalizes_a_dirty_persona_value(tmp_path):
    """手改配置文件/旧版本写进来非字符串时必须归一成字符串，不许让下游炸。"""
    cfg = Config(base=tmp_path)
    cfg.data["assistant_persona"] = 42
    cfg._normalize_pet_settings()
    assert cfg.data["assistant_persona"] == "42"

    cfg.data["assistant_persona"] = None
    cfg._normalize_pet_settings()
    assert cfg.data["assistant_persona"] == ""


def test_the_builtin_persona_tells_it_to_push_ahead_and_remember():
    """人设里要有一条"主动推进 + 记住偏好"的简洁约束（2026-11-21 自主性口径）。

    只写这一层的**行为**，不加角色扮演材料：能自己查证的可逆事先做完再汇报；用户说过
    的偏好与纠正要记住，不让他重复交代。
    """
    builtin = asst_persona.BUILTIN_ASSISTANT_PERSONA
    assert "主动推进" in builtin, builtin
    assert "偏好" in builtin and "重复交代" in builtin, builtin
    # 仍然是"把事办完"的助手口径，不是戏
    for forbidden in ("扮演", "场景", "人设卡"):
        assert forbidden not in builtin
    # 简洁：内置段不长（一条约束，不是一份手册）
    assert len(builtin) <= 700, len(builtin)
