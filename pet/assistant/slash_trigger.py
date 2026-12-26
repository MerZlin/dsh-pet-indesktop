# -*- coding: utf-8 -*-
"""候选面板的触发判据：什么算"用户要挑命令"。

判据只有一处（:func:`trigger_query`），两个入口都往这里取——`panel._sync_slash_palette`
（输入变了）与 `panel.eventFilter`（按键）。

## 为什么中文用户打不出面板（W75-G5 第 2 项，真机不通过）

修前判据是"**落进输入框的第一个字符**是不是斜杠"（`commands.SLASHES`：`/` 与全角
`／`）。而中文标点模式下的微软拼音把 `/` 键映射成 `、`（U+3001）：真机按 `/` 得到
`、`，候选面板元素数 **0**——用户得先 Shift 切英文才用得上命令，而清单第 4 步写的是
"打一个 `/` 面板就浮出来"。

两条路一起堵，因为输入法可能走其中任意一条：

1. **键**（:func:`claims_slash_key`）：输入区空着时按 `/`，这一下本身就是"我要挑命令"，
   不等输入法决定它映射成哪个字。框里落的永远是半角斜杠，与英文模式逐字相同。
2. **字**（:func:`trigger_query` + :func:`canonical_text`）：字符已经落进文档了（有的
   输入法只发 `QInputMethodEvent` 的 commitString，按键根本不到控件），就按同一组触发符
   再判一次，并把那一个标点换回半角——框里显示的字必须与将要执行的命令对得上。
   顿号只在后面确实对得上声明的命令名 / 标题 / 别名时才规范化；`、今天开会` 这类
   普通行首顿号保留原文，绝不换成 `/今天开会` 变成未知命令。

## 为什么触发符比解析器宽一格

`、` 只在**面板**这一层算触发符，`commands.SLASHES` 一个字节都不改：解析器把"以顿号
开头的正文"当成一条认不出的命令，用户那句话就再也发不出去了（`没执行：没有这个命令`）。
所以这里是刻意的一份更宽的表，两侧各有守卫：`test_the_command_parser_still_only_accepts_
the_two_slash_characters` 钉住内核那一侧，`test_a_comma_or_a_slash_inside_the_text_is_
still_just_text` 钉住"正文不许被误判"；顿号路径另有命令名的命中闸
（`_matches_declared_command`），对不上声明的正文连触发都不算。
"""

from __future__ import annotations

from PySide6.QtCore import Qt

from . import commands as commands_mod

#: 中文标点模式（微软拼音）下 `/` 键提交出来的字符。它**只**在本模块算触发符。
IDEOGRAPHIC_COMMA = "\u3001"

#: 面板触发符：两个斜杠（半角 / 全角）+ 输入法把它换成的那个标点。
TRIGGER_CHARS = commands_mod.SLASHES + (IDEOGRAPHIC_COMMA,)

#: 带这些修饰键的按键不抢（Ctrl+/ 这类组合键是别处的快捷键）。
_BUSY_MODIFIERS = (
    Qt.KeyboardModifier.ControlModifier
    | Qt.KeyboardModifier.AltModifier
    | Qt.KeyboardModifier.MetaModifier
)


def _matches_declared_command(word, registry=None) -> bool:
    """IME 顿号后面的词能不能对上实际声明的命令名 / 标题 / 别名（前缀或全等）。

    只认声明表里真实存在的词，**不是**"以顿号开头一律当命令"：`、今天开会` 必须原样
    留在正文里，否则换成 `/今天开会` 会被内核当成未知命令吃掉。也不为单场景造中文
    别名（那只是把同一个坑挪到另一个词上）。
    """
    folded = str(word or "").casefold()
    if not folded:
        return True
    target = commands_mod.DEFAULT_REGISTRY if registry is None else registry
    for spec in target.commands():
        for declared in spec.words:
            if declared.casefold().startswith(folded):
                return True
    return False


def _ideographic_rest(text):
    """→ (顿号之后剩下的原文, 前导空白长度)；不是顿号开头返回 None。"""
    raw = str(text or "")
    head = raw.lstrip()
    if not head or head[0] != IDEOGRAPHIC_COMMA:
        return None
    return head[1:], len(raw) - len(head)


def trigger_query(text, registry=None) -> str | None:
    """"现在在挑命令名吗"——不是就返回 None（普通文本连一次过滤都不跑）。

    判据：**去掉前导空白后第一个字符是触发符**。命令名后面一旦出现空白就进入参数段
    （`/attach C:/a`），那一刻用户在写参数、不在挑命令，候选该收起。所以正文里的斜杠
    （`今天/明天`、`D:/a/b`）一律不是触发——它不在开头。

    中文输入法的顿号只在后面确实能对上声明的命令名 / 别名时才算触发；`、今天开会`
    是普通正文（与 :func:`canonical_text` 同一判据）。
    """
    stripped = str(text or "").lstrip()
    if not stripped or stripped[0] not in TRIGGER_CHARS:
        return None
    rest = stripped[1:].strip()
    if stripped[0] == IDEOGRAPHIC_COMMA and rest:
        word = rest.split(None, 1)[0]
        if not _matches_declared_command(word, registry):
            return None
    if not rest:
        return ""
    if any(char.isspace() for char in rest):
        return None
    return rest


def canonical_text(text, registry=None) -> str:
    """把开头那个**输入法标点**换成半角斜杠，其余逐字不动（已经规范 → 原样返回）。

    只改第一个非空白字符：`、new` → `/new`。不 wholesale 改写、不 trim、不动参数段，
    因为"用户打的那句话"除了这一个符号之外必须原样留着。

    **只在命中声明的命令名 / 标题 / 别名时规范化**（`、new`、`、ne`、`、新对话`、
    `、attach C:/a`）；普通行首顿号句子（`、今天开会`）原文保留，不会被换成斜杠后
    当成未知命令吃掉。只有顿号本身（`、`）照样换成 `/` 用来弹候选。
    """
    raw = str(text or "")
    head = raw.lstrip()
    if not head or head[0] != IDEOGRAPHIC_COMMA:
        return raw
    leading = len(raw) - len(head)
    rest = head[1:]
    body = rest.strip()
    if body:
        word = body.split(None, 1)[0]
        if not _matches_declared_command(word, registry):
            return raw
    return raw[:leading] + commands_mod.SLASH + rest


def apply_canonical(panel) -> str:
    """把面板输入区的触发符换成半角斜杠，返回规范化之后的正文（面板只留一行钩子）。

    入参按**鸭子类型**取面板的两个既有接缝（`input_text` / `set_input_text` /
    `_set_composer_cursor`），与 `state_row.attach_state_action` 同一条做法：`panel.py`
    有行数预算守卫，这段"改字 + 挪光标"属于本模块。
    """
    text = panel.input_text()
    command_registry = getattr(panel, "command_registry", None)
    registry = command_registry() if callable(command_registry) else None
    fixed = canonical_text(text, registry=registry)
    if fixed != text:
        panel.set_input_text(fixed)
        panel._set_composer_cursor(len(fixed))
    return fixed


def claims_slash_key(event, *, composing: bool, text: str) -> bool:
    """这一次按键算不算"在空着的输入区开头打斜杠"（True = 由面板接管）。

    三条边界，每一条都是"不许抢"：
    ① 组合态里一个键都不抢（那一刻 `/` 可能是输入法正在打的符号）；
    ② 输入区已经有正文就不抢（正文里的 `/` 是正文，一个字符都不许动）；
    ③ 带 Ctrl/Alt/Meta 的组合键不抢（那是别处的快捷键）。
    """
    if composing or str(text or "").strip():
        return False
    if event.modifiers() & _BUSY_MODIFIERS:
        return False
    if event.key() == Qt.Key.Key_Slash:
        return True
    return str(event.text() or "") in TRIGGER_CHARS
