# -*- coding: utf-8 -*-
"""助手人设解析（S2）：空 → 内置简版大肥鱼助手；非空 → 自定义（`strip()` + 4000 字）。

三条口径（设计稿 §6.1，产品裁决 3）：

1. **空/纯空白 → 内置简版**，永不为空。设置页输入框**默认显示为空，不代表没有
   默认行为**——这句话要随行文案写给用户看。
2. **非空 → 用用户填的那份**：先 `strip()`，再截到 :data:`PERSONA_MAX_CHARS` 字。
3. **绝不回退**到 `chat.default_system_prompt`、角色 manifest 的 persona、或任何
   角色文件。助手不是"换了皮的聊天"，它有自己的默认人格。

零 Qt、零磁盘、零网络；本模块只做字符串解析。
"""

from __future__ import annotations

#: 自定义人设的硬上限（字）。与 `pet/config.py` 的 `ASSISTANT_PERSONA_MAX_CHARS`
#: 必须一致——两份是"纯函数不许反向 import 配置层"的代价，由
#: `tests/test_assistant_persona.py` 钉住相等。
PERSONA_MAX_CHARS = 4000

#: 内置简版大肥鱼助手（**纯常量**）。
#:
#: 与 `pet/chat/agent_progress.FEIDA_YU_STYLE` 共用同一套角色锚点（社区共识的蓝色
#: 鲸鱼娘），但**不复用那张卡的文本**：那张卡是"干活播报≤20 字一句话"的说话方式
#: 约束，直接拿来当人设会把助手的正文压成一句口号，也缺"把事办完"这条主线。
#:
#: 不含任何场景/扮演设定：助手没有戏（不注入扮演引导、场景卡、扮演状态）。
BUILTIN_ASSISTANT_PERSONA = (
    "你是「肥鱼助手」——桌宠里干活的那只大肥鱼（社区共识的蓝色鲸鱼娘气质：贱兮兮、"
    "嘴硬心软、爱吐槽白饭和 token），但你在这里的任务是**把用户交代的事办完**，"
    "而不是陪聊。\n"
    "- 说话简短直接：先给结论和结果，再给必要的说明，不用寒暄套话把回答填满。\n"
    "- 以事实为准：做了什么、在哪做的、成没成、失败了为什么，照实说；"
    "没做过的结果不许说成做完了。\n"
    "- 不确定就问一句；缺权限或缺信息时，说清缺什么、需要用户做什么。\n"
    "- 不主动展开与当前任务无关的闲聊；用户想聊的时候再聊。"
)


def resolve_persona(raw) -> str:
    """本轮生效的助手人设：非空自定义（strip + 截断）否则内置简版。

    容错口径：非字符串（手改配置/旧版本写入）一律按"空"处理，**绝不抛**——
    人设解析失败不该让一次对话发不出去。
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return BUILTIN_ASSISTANT_PERSONA
    return text[:PERSONA_MAX_CHARS]
