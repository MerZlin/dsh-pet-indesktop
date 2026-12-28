# -*- coding: utf-8 -*-
"""斜杠命令的**界面接线**（C2）：候选面板 + 每条命令的真实绑定。

上一批（C1）只做了内核（`pet/assistant/commands.py`：解析 / 候选 / 注册表 / 派发），
一个字节的界面都没碰。这一批把它接到输入框上——所以本文件钉的是**用户能看见的那一层**：

1. **只有输入开头的斜杠才弹候选**。正文里的 `/`（`D:/a/b`、`http://x/y`、`s/old/new/g`、
   第二行粘贴的 `/new`）一个都不许被当成命令，而且普通字符**一次 `suggest` 都不许跑**
   （C1 实测 12–20 µs/次，每个字都付就是白烧）——用调用计数钉，不靠"看起来没问题"。
2. **候选面板不许抢输入法**。A2 修过"组合态 Enter 被当成发送"，面板是同一个坑的第二层：
   组合态里 Up/Down/Enter/Tab 全部留在输入法手里，而且面板的出现/消失不许改动输入区
   文档，也不许把焦点从输入框拿走（拿走了下次上屏就落到别处）。
3. **每条命令都真的绑上了动作**（2026-10-31 SLASH-3 起不再写条数：计数型注释已经漂过一次）。绑不上的（`/model`）如实说"这里还不能换"，不写配置、
   不假装执行——`test_slash_model_degrades_honestly` 用配置快照盯这一条。
4. **`/clear` 必须走 `pet/chat/exec_confirm` 的确认卡**（A7 那张：真实按下、nonce、
   60s 期限），取消之后数据不变。这条用例同时断言"弹出来的确实是那张卡"，
   防止以后有人用 `QMessageBox` 另造一套。
5. **命令一律不进模型**：全部命令跑完，`service.sent` 必须还是空的。模型调用是钱和
   权限，本地指令漏进请求就是两条都赔。

`retry_last_turn` 的入口**不解析命令**（重跑 `/new` 是另一种语义），这一条单独钉。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QInputMethodEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import commands as commands_mod  # noqa: E402
from pet.assistant import command_center as center_mod  # noqa: E402
from pet.assistant import session as session_view  # noqa: E402
from pet.chat import memory_binding  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from tests.assistant_qt_support import wait_for_command_card, wait_for_command_decision  # noqa: E402
from tests.test_assistant_panel import _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 小工具
def _open_palette(panel, text: str):
    panel.set_input_text(text)
    _pump_deferred()
    return panel.slash_palette()


def _rows(panel) -> list:
    return panel.slash_palette().row_widgets()


def _grouped_names() -> list[str]:
    order = {group: index for index, group in enumerate(commands_mod.GROUPS)}
    return [spec.name for _, spec in sorted(
        enumerate(commands_mod.BUILTIN_SPECS),
        key=lambda pair: (order[pair[1].group], pair[0]))]


def _row_texts(row) -> list[str]:
    return [
        label.text()
        for label in row.findChildren(QLabel)
        if label.text()
    ]


def _press(widget, key) -> None:
    QTest.keyClick(widget, key)
    _pump_deferred()


def _seed_session(panel, *texts: str) -> None:
    """往当前会话里放几条真实消息（`/clear` 要有内容才谈得上清空）。"""
    for text in texts:
        panel.session.messages.append(ChatMessage("user", text))
    panel.store.save(panel.session)
    panel._load_session()
    _pump_deferred()


# ---------------------------------------------------------------- 9. 内核新增的帮助正文
def test_render_help_is_declaration_driven():
    text = commands_mod.render_help()
    for spec in commands_mod.BUILTIN_SPECS:
        assert spec.label in text
        assert spec.summary in text
    only = commands_mod.render_help(name="clear")
    assert "/clear" in only and "/history" not in only


@pytest.fixture
def bound_memory_store(monkeypatch):
    """已绑定记忆库：连接当前不可用（provider 返回 None），旧库回退被禁止。"""
    monkeypatch.setattr(memory_binding, "_provider", None)
    monkeypatch.setattr(memory_binding, "_harness_roots", set())
    return memory_binding


# ---------------------------------------------------------------- 2b. 中文输入法下的斜杠
def _key(widget, key, text=""):
    from PySide6.QtGui import QKeyEvent

    return QApplication.sendEvent(
        widget,
        QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier, text),
    )


def _ime_commit(widget, text: str) -> None:
    commit = QInputMethodEvent("", [])
    commit.setCommitString(text)
    QApplication.sendEvent(widget, commit)
    _pump_deferred()


def test_the_command_parser_still_only_accepts_the_two_slash_characters():
    """`、` 只是**面板**的触发符，不是命令标记：内核只认 `/` 与 `／`。

    两边刻意不同：把 `、` 也写进解析器，等于让"以顿号开头的正文"变成一条认不出的
    命令（`没执行：没有这个命令`），用户那句话就发不出去了。
    """
    assert commands_mod.SLASHES == ("/", "\uff0f")
    assert commands_mod.parse_input("、new").is_command is False
    assert commands_mod.parse_input("\uff0fnew").is_command is True
