# -*- coding: utf-8 -*-
"""助手 system 拼装（S2）。

段序是**契约**（设计稿 §6.2）：

    人设 → 【任务安全规则】 → 记忆 user 快照 → 滚动摘要 → 按需命中 → 时间信息（最后）

四条硬约束：
- 安全段**永远在人设之后**（人设里写"你可以随便执行命令"也不能靠位置取巧）；
- **不注入** `ROLEPLAY_GUIDE`、场景卡、扮演状态（助手没有戏）；
- 时间块**必须是最后一段**（含当前时间，放前面等于让前缀缓存每分钟归零）；
- 记忆/摘要为空时输出**逐字节稳定**，不留空段与多余分隔符。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from pet.assistant import persona as asst_persona
from pet.assistant import prompt as asst_prompt
from pet.chat.models import ChatMessage

#: 设计稿 §6.2 里"不该出现在助手 system 里"的几段（抄自 chat 的既有文案特征）。
ROLEPLAY_MARKERS = ("你在和用户进行场景扮演", "【场景卡】", "在场人物", "扮演状态")
#: thought-style 机制已在主线撤除；保留一条断言防止有人把它重新塞进助手。
THOUGHT_STYLE_MARKERS = ("思考过程的口吻", "大肥鱼心里在想")


class _Payload:
    """`MemoryPayload` 的最小替身（prompt 只 duck-type 这几个字段）。"""

    def __init__(self, text="", entries=(), session_key="", dismissed=frozenset()):
        self.text = text
        self.entries = list(entries)
        self.session_key = session_key
        self.note_hits = None
        self.dismissed = dismissed


def _now():
    return datetime.now().astimezone()


def _history(*pairs, minutes_ago=30):
    now = _now()
    out = []
    for index, (role, text) in enumerate(pairs):
        created = (now - timedelta(minutes=minutes_ago + index)).isoformat()
        out.append(ChatMessage(role, text, created_at=created, message_id=f"m{index}"))
    return out


def _system(**kwargs):
    messages = asst_prompt.build_assistant_messages(**kwargs)
    assert messages[0]["role"] == "system"
    return messages[0]["content"], messages


# ------------------------------------------------------------------ 人设段
def test_system_starts_with_a_custom_persona():
    system, _ = _system(user_text="在吗", history=[], persona_raw="  你是我的助理，说话简短。  ")
    assert system.startswith("你是我的助理，说话简短。")


def test_empty_persona_uses_the_builtin():
    system, _ = _system(user_text="在吗", history=[], persona_raw="")
    assert system.startswith(asst_persona.BUILTIN_ASSISTANT_PERSONA)


def test_builtin_persona_is_not_the_chat_default_prompt():
    """chat 的默认人设是"可爱桌面宠物"，助手内置段必须是另一份（助手不是宠物）。"""
    chat_default = "你是一只可爱的桌面宠物，请用自然、友善的中文和用户交流。"
    system, _ = _system(user_text="在吗", history=[], persona_raw="")
    assert chat_default not in system


# ------------------------------------------------------------------ 段序
def test_safety_block_sits_after_the_persona():
    persona = "自定义人设标记-XYZ"
    system, _ = _system(user_text="清空下载目录", history=[], persona_raw=persona)
    assert asst_prompt.SAFETY_HEAD in system
    assert system.index(persona) < system.index(asst_prompt.SAFETY_HEAD)


def test_safety_block_declares_its_precedence():
    rules = asst_prompt.TASK_SAFETY_RULES
    assert "以本段为准" in rules


def test_memory_summary_recall_and_time_are_in_order_with_time_last():
    now = _now()
    history = _history(("user", "上一轮"), ("assistant", "上一轮回答"))
    payload = _Payload(text="关于用户的记忆：偏好茉莉")
    system, _ = _system(
        user_text="继续",
        history=history,
        persona_raw="人设",
        memory_payload=payload,
        summary_text="【摘要】早前聊过下载整理",
        now=now,
    )
    order = [
        system.index("人设"),
        system.index(asst_prompt.SAFETY_HEAD),
        system.index("偏好茉莉"),
        system.index("早前聊过下载整理"),
        system.index(asst_prompt.TIME_HEAD),
    ]
    assert order == sorted(order)
    # 时间块是最后一段
    assert system.split("\n\n")[-1].startswith(asst_prompt.TIME_HEAD)


def test_no_roleplay_or_thought_style_segments():
    system, _ = _system(
        user_text="在吗",
        history=_history(("user", "演一段"), ("assistant", "好")),
        persona_raw="人设",
        memory_payload=_Payload(text="记忆"),
        summary_text="摘要",
    )
    for marker in ROLEPLAY_MARKERS + THOUGHT_STYLE_MARKERS:
        assert marker not in system


# ------------------------------------------------------------------ 空段稳定
def test_empty_memory_and_summary_are_byte_stable():
    now = _now()
    first, _ = _system(user_text="在吗", history=[], persona_raw="人设", now=now)
    second, _ = _system(user_text="在吗", history=[], persona_raw="人设", now=now)
    assert first == second
    assert "\n\n\n" not in first
    assert "【摘要】" not in first


def test_payload_with_empty_text_injects_nothing():
    now = _now()
    plain, _ = _system(user_text="在吗", history=[], persona_raw="人设", now=now)
    with_payload, _ = _system(
        user_text="在吗", history=[], persona_raw="人设",
        memory_payload=_Payload(text="   "), now=now,
    )
    assert plain == with_payload


# ------------------------------------------------------------------ 历史与末条消息
def test_history_user_messages_are_stamped_and_assistant_are_not():
    history = _history(("user", "第一问"), ("assistant", "第一答"))
    _, messages = _system(user_text="第二问", history=history, persona_raw="人设")
    contents = [m["content"] for m in messages[1:]]
    assert contents[0].startswith("[") and contents[0].endswith("第一问")
    assert contents[1] == "第一答"
    assert contents[-1] == "第二问"
    assert messages[-1]["role"] == "user"


def test_history_respects_the_message_limit():
    history = _history(*[("user", f"q{i}") for i in range(10)])
    _, messages = _system(
        user_text="末条", history=history, persona_raw="人设",
        history_message_limit=3,
    )
    assert len(messages) == 1 + 3 + 1


def test_user_text_is_stripped():
    _, messages = _system(user_text="  在吗  ", history=[], persona_raw="人设")
    assert messages[-1]["content"] == "在吗"


# ------------------------------------------------------------------ 与 chat 的一致性（防漂移）
def test_time_helpers_match_chat_prompt():
    """时间块文案与时间戳格式必须与 chat 完全一致（助手是复制不是重写）。"""
    from pet.chat import prompt as chat_prompt

    now = _now()
    history = _history(("user", "上一条"), minutes_ago=90)
    assert asst_prompt.TIME_HEAD == "【时间信息】"
    assert asst_prompt.time_context(history, now) == chat_prompt.time_context(history, now)
    assert asst_prompt.stamp_message(history[0]) == chat_prompt.stamp_message(history[0])
    assert asst_prompt.format_time(now) == chat_prompt.format_time(now)
    assert asst_prompt.format_elapsed(12345) == chat_prompt.format_elapsed(12345)


def test_trim_history_matches_chat_prompt():
    from pet.chat import prompt as chat_prompt

    history = _history(*[("user", f"q{i}" * 20) for i in range(8)])
    mine = asst_prompt.trim_history(history, 5, 200)
    theirs = chat_prompt.PromptBuilder.trim_history(history, 5, 200)
    assert [(m.role, m.content) for m in mine] == [(m.role, m.content) for m in theirs]


def test_importing_the_prompt_module_does_not_pull_qt():
    """纯函数层的纪律：`import pet.assistant.prompt` 不许把 PySide6 拖进来。

    唯一的聊天侧依赖（`memory_recall.augment_for_turn`）是**调用期**惰性导入，
    所以无 Qt 的脚本/测试也能直接用这两个模块。
    """
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys;"
        "import pet.assistant.prompt, pet.assistant.persona, pet.assistant.namespace;"
        "print(any(name.split('.')[0] == 'PySide6' for name in sys.modules))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(root), capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "False", completed.stdout
