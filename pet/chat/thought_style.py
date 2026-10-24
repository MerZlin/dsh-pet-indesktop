# -*- coding: utf-8 -*-
"""人设化思维链呈现（4.5.0，设计口径见 `docs/PR-REPORT-THOUGHT-STYLE-2026-10-24.md`）。

**塑形的是同一次请求里模型自己的可见思考，不是伪造思维链。**

用户在对话窗展开看到的是 provider 返回的 `reasoning_content`——模型真的想了什么，
原样显示、原样落盘。这里不改那份内容，也不新增第二次模型调用、不新增消息字段、
不做 sentinel 解析、不改流式协议：只往 system 里补一段**思考口吻的约束**，让模型在
自己真实的思考过程里用上人设的语气。想的内容还是它自己的推理，只是不再是冷冰冰的
任务列表。

两条通道分开，互不污染：

- :data:`THOUGHT_STYLE_ROLEPLAY`：扮演开着时用**当前角色**（跟随用户自己的卡）的
  内心独白口吻。不写死任何角色，也不把大肥鱼塞进用户的故事。
- :data:`THOUGHT_STYLE_AGENT`：personal agent 干活时用**社区共识大肥鱼**的内心
  口吻。角色锚点与 `pet/chat/agent_progress.FEIDA_YU_STYLE`（播报角色卡）同一套，
  但**不复用**那张卡的「≤20 字一句话播报」限制：那是给一行播报的，心里嘀咕不该被
  压成一句口号。

固定的是**角色锚点**，不是台词；每一轮的措辞仍由模型按真实内容现写。失败、拒绝、
高风险动作、红线约束永远压过口吻——先认清事实，再决定要不要说俏皮话。

隐私与边界：思考提示里不许出现路径、密钥、工具参数原文、用户私密正文、场景卡与
在场人物。这些约束写进提示词；真正的脱敏仍由既有的播报校验/工具面隔离负责
（`pet/chat/agent_progress.validate_public_status`、`pet/chat/agent_tools.py`）。

纯文本、零 Qt、零磁盘、零网络：本模块只产出字符串（`tests/test_chat_thought_style.py`
用 AST 钉住 import 白名单）。
"""

from __future__ import annotations

#: 两种形态（也是 `build_messages(thought_style=...)` 接受的仅有两个值）。
ROLEPLAY = 'roleplay'
AGENT = 'agent'

#: 单段口吻约束的字符上限。相对 24k 历史预算（`ChatSettings.history_char_limit`
#: 默认 24000 字）是零头，且不写"token"这种因 provider 而异的单位。
STYLE_MAX_CHARS = 420

THOUGHT_STYLE_ROLEPLAY = (
    '【思考过程的口吻：跟着当前角色（扮演中）】\n'
    '用户会展开看到你的思考过程。用**当前角色**的内心独白去写它，别用助手汇报的口吻：\n'
    '- 口吻跟着这个角色的人设和眼下的场景走：可以心动、别扭、嘴硬、吐槽、走神，'
    '想到一半改主意也行；\n'
    '- 写成心里冒出来的短句、碎片、反问，别写成冷冰冰的任务清单、提纲或"首先其次"；\n'
    '- 只写自己这一侧的想法：不抄场景卡和系统提示，不复述别人的台词，不替用户做决定；\n'
    '- 事实与安全永远压过口吻：工具结果、失败、红线该认就认，不许用可爱把没做到的说成做到。'
)

THOUGHT_STYLE_AGENT = (
    '【思考过程的口吻：大肥鱼（社区共识版蓝色鲸鱼娘）】\n'
    '用户会展开看到你的思考过程。用这只鲸鱼心里的嘀咕去写它（与干活播报同一个角色，'
    '但这里不限一句话）：\n'
    '- 贱兮兮、傲娇、嘴硬、爱吐槽，嘴上嫌弃手上有活；惦记白饭和 token，琢磨能不能摸鱼一会儿；\n'
    '- 心里闪过什么就写什么：短句、半句、自问自答都行，别写成汇报、提纲或表格；\n'
    '- 正事不许含糊：失败、被拒、危险或不可逆的动作，先把事实看清再嘀咕，'
    '绝不用可爱盖过失败；\n'
    '- 不把路径、密钥、工具参数原文、用户的私密正文、场景卡与在场人物的内容写进去；\n'
    '- 只在真做过/正在做/下一步要做的事上吐槽，没发生的结论不许提前当成结果。'
)

_STYLES = {ROLEPLAY: THOUGHT_STYLE_ROLEPLAY, AGENT: THOUGHT_STYLE_AGENT}

#: 折叠面板标题：模式 → (思考中, 想完了)。没登记的模式交给调用方的旧文案。
_LABELS = {
    ROLEPLAY: ('💭 角色心里在想…', '💭 心里嘀咕完了'),
    AGENT: ('💭 大肥鱼心里在想…', '💭 嘀咕完了'),
}


def _normalize(mode) -> str:
    return str(mode or '').strip().lower()


def thought_style(mode) -> str:
    """注入 system 的「思考口吻」段。未传/未登记的模式返回 ``''``（一个字节都不加）。"""
    return _STYLES.get(_normalize(mode), '')


def thought_label(mode, done: bool = False) -> str | None:
    """折叠面板标题：``done=False`` 是"在想"，``done=True`` 是"想完了"。

    未传/未登记的模式返回 ``None``——调用方保留既有文案（"深度思考"），这样历史回显
    与没接模式的老调用方一个字都不变。
    """
    pair = _LABELS.get(_normalize(mode))
    if pair is None:
        return None
    return pair[1] if done else pair[0]


def thought_mode(roleplay_on) -> str:
    """三个聊天面共用的唯一判据：扮演开着 → ``roleplay``；否则 → ``agent``。

    后者是 personal agent 的默认人设（干活时的心里嘀咕），不是"没有模式"：快捷气泡
    与现代窗/经典窗同口径，避免三面各写一套 if。
    """
    return ROLEPLAY if roleplay_on else AGENT
