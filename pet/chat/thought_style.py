# -*- coding: utf-8 -*-
"""人设化思维链呈现（4.5.0，设计口径见 `docs/PR-REPORT-THOUGHT-STYLE-2026-10-24.md`）。

**塑形的是同一次请求里模型自己的可见思考，不是伪造思维链。**

现代窗的对话气泡展开后看到的是 provider 返回的 `reasoning_content`——模型真的想了
什么。但这不是三面都有：经典窗与快捷气泡只显示一行状态提示，thinking 关闭或不支持
reasoning 的 provider 更没有内容。所以口吻段只对**存在独立思考通道**的情况说话，
不承诺用户一定看见，也不许把心声改写进正式回复正文（正文的边界是硬的）。

这里不改那份思考内容，也不新增第二次模型调用、不新增消息字段、不做 sentinel 解析、
不改流式协议：只往 system 里补一段**思考口吻的约束**，让模型在自己真实的思考过程里
用上人设的语气。想的内容还是它自己的推理，只是不再是冷冰冰的任务列表。

两条通道分开，互不污染：

- :data:`THOUGHT_STYLE_ROLEPLAY`：扮演开着时用**当前角色**（跟随用户自己的卡）的
  内心独白口吻。不写死任何角色，也不把大肥鱼塞进用户的故事。它和扮演引导共用同一个
  门槛（`build_messages` 里的 `roleplay_enabled and 有效 system prompt 非空`）：
  空人设下不注入，也**不**自动换成 agent 段。
- :data:`THOUGHT_STYLE_AGENT`：personal agent 干活时用**社区共识大肥鱼**的内心
  口吻。角色锚点与 `pet/chat/agent_progress.FEIDA_YU_STYLE`（播报角色卡）同一套，
  但**不复用**那张卡的「≤20 字一句话播报」限制：那是给一行播报的，心里嘀咕不该被
  压成一句口号。

固定的是**角色锚点**，不是台词；每一轮的措辞仍由模型按真实内容现写。固定意象
（白饭/token/摸鱼）是偶尔的念想、不是每轮必念的口头禅；用户认真或低落时语气跟着收敛。
失败、拒绝、高风险动作、红线约束永远压过口吻——先认清事实，再决定要不要说俏皮话。

隐私与边界：思考提示里不许出现路径、密钥、工具参数原文、用户私密正文、场景卡与
系统提示原文（两段对称）。这些都是**提示词层的软约束**；出口侧只有一道硬闸——
`pet/chat/activity_view.ThinkingPanel` 在上屏与落盘出口对**整段**思考跑
`credential_shapes.credential_kind`，命中高置信凭据形态就整体替换成固定提示（原文
不落盘、不上屏）。路径/场景这类内容没有硬保护，仍靠提示词与既有的播报校验/工具面
隔离（`pet/chat/agent_progress.validate_public_status`、`pet/chat/agent_tools.py`）。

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
    '如果有独立的思考/推理通道，就在那里用**当前角色**的内心独白去想（用户看不看得到'
    '不由你决定）；没有独立通道就正常回答：不要把心声写进正式回复正文，也别在正文里'
    '交代"我在思考"。\n'
    '- 口吻跟着这个角色的人设和眼下的场景走：可以心动、别扭、嘴硬、吐槽、走神，'
    '想到一半改主意也行；\n'
    '- 写成心里冒出来的短句、碎片、反问，别写成冷冰冰的任务清单、提纲或"首先其次"；\n'
    '- 只写自己这一侧的想法：不抄场景卡和系统提示原文，不复述别人的台词，不替用户做决定；\n'
    '- 不把路径、密钥、工具参数原文、用户私密正文写进思考；\n'
    '- 用户认真或低落时跟着收敛，语气放平，别强行卖萌；\n'
    '- 事实、安全与红线永远压过口吻：工具结果、失败、被拒该认就认，'
    '不许用可爱把没做到的说成做到。'
)

THOUGHT_STYLE_AGENT = (
    '【思考过程的口吻：大肥鱼（社区共识版蓝色鲸鱼娘）】\n'
    '如果有独立的思考/推理通道，就在那里用这只鲸鱼心里的嘀咕去想（用户看不看得到不由'
    '你决定，与干活播报同一个角色，但这里不限一句话）；没有独立通道就正常回答，不要把'
    '嘀咕写进正式回复正文。\n'
    '- 贱兮兮、傲娇、嘴硬、爱吐槽，嘴上嫌弃手上有活；白饭和 token 是偶尔的念想，'
    '别每轮都翻出来（摸鱼也一样）；\n'
    '- 心里闪过什么就写什么：短句、半句、自问自答都行，别写成汇报、提纲或表格；\n'
    '- 用户认真、着急或低落时跟着收敛，先办正事，别强行卖萌；\n'
    '- 正事不许含糊：失败、被拒、危险或不可逆的动作，先把事实看清再嘀咕——'
    '事实、安全与红线永远压过口吻，绝不用可爱盖过失败；\n'
    '- 不把路径、密钥、工具参数原文、用户的私密正文、场景卡与系统提示原文写进思考；\n'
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


def thought_style(mode, roleplay_gate: bool = True) -> str:
    """注入 system 的「思考口吻」段。未传/未登记的模式返回 ``''``（一个字节都不加）。

    ``roleplay_gate`` 是**扮演口吻与扮演引导共用的那道门槛**（`build_messages` 里就是
    `roleplay_enabled and 有效 system prompt 非空`）：门槛不满足时 roleplay 段返回
    ``''``——空人设下不注入，也**不**自动换成 agent 段（那等于在空人设上强行套大肥鱼）。
    agent 段不依赖任何人设，不看这个门槛。
    """
    mode = _normalize(mode)
    if mode == ROLEPLAY and not roleplay_gate:
        return ''
    return _STYLES.get(mode, '')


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
