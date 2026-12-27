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
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as session_view  # noqa: E402
from pet.assistant import slash_palette as palette_mod  # noqa: E402
from pet.chat import memory_binding  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from tests.assistant_qt_support import wait_for_command_card, wait_for_command_decision  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred  # noqa: E402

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


# ---------------------------------------------------------------- 1. 只认开头的斜杠
@pytest.mark.parametrize("text", [
    "D:/proj/a/b",
    "C:/Users/me/Desktop",
    "http://example.com/x/y",
    "https://example.com/new",
    "s/old/new/g",
    "看下 /new 这条命令",
    "  hi /new",
    "正则 /a+/g 是什么意思",
])
def test_ordinary_text_never_opens_the_palette_and_never_filters(tmp_path, monkeypatch, text):
    """正文里的斜杠不是命令，而且**一次 `suggest` 都不许跑**（普通字符零额外成本）。"""
    panel, _service, _cfg = _panel(tmp_path)
    calls: list = []
    registry = panel.command_registry()
    original = registry.suggest

    def counting(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, "suggest", counting)
    try:
        panel.set_input_text(text)
        _pump_deferred()
        assert panel.slash_palette_open() is False, text
        assert calls == [], f"普通文本不该触发候选过滤：{text}"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_bare_slash_opens_every_command_from_the_declaration(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        palette = _open_palette(panel, "/")
        assert panel.slash_palette_open() is True
        assert palette.isHidden() is False, "候选面板要真的落成控件（不是只置了个标记）"
        names = [row.candidate().name for row in _rows(panel)]
        assert names == _grouped_names(), "候选按 CommandSpec.group 稳定分组，组内保持声明序"
        assert palette.group_headers() == commands_mod.GROUPS
        groups = [row.candidate().spec.group for row in _rows(panel)]
        seen = []
        for group in groups:
            if not seen or seen[-1] != group:
                seen.append(group)
        assert seen == list(palette.group_headers()), "同组候选必须连续展示"
        labels = [label.text() for label in palette.findChildren(QLabel, "assistant-slash-group")]
        assert set(commands_mod.GROUPS) <= set(labels), labels
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_typing_narrows_the_candidates_and_the_argument_phase_closes_them(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/n")
        narrowed = [row.candidate().name for row in _rows(panel)]
        assert "new" in narrowed
        # 已经在写参数了（命令名后面有空白）：不再是他"正在挑命令"的时刻
        _open_palette(panel, "/attach C:/a")
        assert panel.slash_palette_open() is False
        assert panel.slash_palette().isHidden() is True
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 2. 一行候选说什么
def test_a_row_carries_name_title_summary_danger_and_argument_hint(tmp_path):
    """命令名 + 中文名 + 一句话说明 + 参数提示 + 危险档（C1 的声明表原样上屏）。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/")
        rows = {row.candidate().name: row for row in _rows(panel)}
        clear_texts = _row_texts(rows["clear"])
        assert "/clear" in clear_texts
        assert "清空对话" in clear_texts
        assert "清空当前这段对话，之后找不回来" in clear_texts
        assert commands_mod.DANGER_LABELS[commands_mod.DANGER_DESTRUCTIVE] in clear_texts
        model_texts = _row_texts(rows["model"])
        assert "模型名" in " ".join(model_texts), model_texts
        # 不吃参数的命令不许冒出参数提示
        assert "模型名" not in " ".join(_row_texts(rows["new"]))
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_chinese_alias_hit_shows_the_alias_the_user_typed(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/清空")
        rows = _rows(panel)
        assert rows and rows[0].candidate().name == "clear"
        assert rows[0].candidate().alias == "清空对话" or rows[0].candidate().alias
        assert "清空" in " ".join(_row_texts(rows[0]))
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 3. 键盘
def test_arrow_keys_move_the_selection_and_enter_runs_the_selected_command(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        # 焦点断言要求窗口是活的（offscreen 下 `hasFocus()` 只有在 shown 之后才成立）
        panel.show()
        _pump_deferred()
        _open_palette(panel, "/")
        palette = panel.slash_palette()
        assert palette.current_index() == 0
        _press(panel.input, Qt.Key.Key_Down)
        _press(panel.input, Qt.Key.Key_Down)
        assert palette.current_index() == 2, "Up/Down 只在候选里挪，不动输入框文本"
        assert panel.input_text() == "/"
        assert palette.selected_name() == "model"
        # 高亮是行上的属性（QSS 靠它上色），不是"看起来像"
        assert [row.property("selected") for row in _rows(panel)].count(True) == 1
        # 窗口高度只放得下前半屏候选：用查询收窄到 /history 再回车（同一条派发路径）。
        _open_palette(panel, "/hist")
        rows = [row.candidate().name for row in _rows(panel)]
        assert rows == ["history"], rows
        assert palette.current_index() == 0
        _press(panel.input, Qt.Key.Key_Return)
        # 2026-11-01 结构回接：没有历史页了——`/history` 把焦点放进侧栏的搜索框
        assert panel.current_page() == asst_panel.PAGE_CONVERSATION
        assert panel.session_search.hasFocus(), "「历史对话」= 去搜会话"
        assert service.sent == [], "/history 是本地导航，不许进模型"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_up_wraps_to_the_last_candidate(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/")
        _press(panel.input, Qt.Key.Key_Up)
        assert panel.slash_palette().current_index() == len(commands_mod.BUILTIN_SPECS) - 1
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_tab_completes_without_running_and_keeps_the_palette_out_of_the_way(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        before = panel.current_session_id()
        _open_palette(panel, "/新")
        _press(panel.input, Qt.Key.Key_Tab)
        assert panel.input_text() == "/new"
        assert panel.slash_palette_open() is False, "补全之后不该立刻又弹回来"
        assert panel.current_session_id() == before, "Tab 只是补全，不执行"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_tab_leaves_a_separator_for_commands_that_take_arguments(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/att")
        _press(panel.input, Qt.Key.Key_Tab)
        assert panel.input_text() == "/attach "
        assert panel.slash_palette_open() is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_escape_closes_the_palette_and_keeps_what_was_typed(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/new")
        _press(panel.input, Qt.Key.Key_Escape)
        assert panel.slash_palette_open() is False
        assert panel.input_text() == "/new", "Esc 只关候选，不吞用户打的字"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_click_on_a_row_runs_that_command(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/")
        rows = {row.candidate().name: row for row in _rows(panel)}
        QTest.mouseClick(rows["task"], Qt.MouseButton.LeftButton)
        _pump_deferred()
        assert panel.current_page() == asst_panel.PAGE_TASK_LOG
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 4. 输入法组合态
def test_ime_composition_keeps_every_key_including_enter_and_arrows(tmp_path):
    """A2 那口坑的第二层：组合态里面板不许抢 Enter/Up/Down，也不许动输入区。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.input.setFocus()
        _open_palette(panel, "/")
        palette = panel.slash_palette()
        assert panel.slash_palette_open() is True

        preedit = QInputMethodEvent("xinzeng", [])
        QApplication.sendEvent(panel.input, preedit)
        _pump_deferred()
        assert panel._ime_composing is True

        _press(panel.input, Qt.Key.Key_Return)
        assert service.sent == [], "组合态的 Enter 归输入法，不许执行候选"
        assert panel.slash_palette_open() is True, "组合态里面板的开关不受键盘影响"
        assert panel.input_text().strip() == "/", "组合态的 Enter 只该交给输入法"
        assert palette.current_index() == 0

        _press(panel.input, Qt.Key.Key_Down)
        assert palette.current_index() == 0, "组合态里 Up/Down 是输入法在翻候选词"

        commit = QInputMethodEvent("", [])
        commit.setCommitString("命令")
        QApplication.sendEvent(panel.input, commit)
        _pump_deferred()
        assert panel._ime_composing is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_palette_never_takes_focus_from_the_input(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.input.setFocus()
        _pump_deferred()
        _open_palette(panel, "/")
        _pump_deferred()
        assert panel.input.hasFocus(), "焦点被候选面板拿走，输入法上屏就落到别处去了"
        palette = panel.slash_palette()
        assert palette.focusPolicy() == Qt.FocusPolicy.NoFocus
        for row in palette.row_widgets():
            assert row.focusPolicy() == Qt.FocusPolicy.NoFocus
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_show_and_hide_do_not_touch_the_input_document(tmp_path):
    """面板出现/消失不改输入区（组合态与光标都在输入框自己身上）。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/new")
        _pump_deferred()
        cursor_before = panel.input.textCursor().position()
        panel._close_slash_palette()
        _pump_deferred()
        panel._sync_slash_palette()
        _pump_deferred()
        assert panel.input_text() == "/new"
        assert panel.input.textCursor().position() == cursor_before
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 5. 命令的绑定
def test_every_declared_command_has_a_handler(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        registry = panel.command_registry()
        assert registry.unbound() == (), "有命令没接上执行入口"
        for spec in commands_mod.BUILTIN_SPECS:
            assert callable(registry.handler(spec.name)), spec.name
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_three_navigation_commands_really_navigate(tmp_path):
    """`/history` / `/settings` / `/task` 都真的导航，且一个字节都不进模型。

    2026-11-01 结构回接：`/history` 不再切一整页（历史页撤了），它把焦点放进**常驻
    侧栏**的搜索框，所以"当前页"仍停在对话页——判据换成"焦点落在搜索框里"。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.show()
        _pump_deferred()
        for text, page in (
            ("/settings", asst_panel.PAGE_SETTINGS),
            ("/task", asst_panel.PAGE_TASK_LOG),
        ):
            panel.set_input_text(text)
            panel.send_message()
            _pump_deferred()
            assert panel.current_page() == page, text
            assert service.sent == [], f"{text} 不许进模型"
            assert panel.input_text() == "", f"{text} 执行后输入框要清空"
            panel.back_to_conversation()
            _pump_deferred()
        panel.set_input_text("/history")
        panel.send_message()
        _pump_deferred()
        assert panel.current_page() == asst_panel.PAGE_CONVERSATION, "/history 不切页"
        assert panel.session_search.hasFocus(), "/history 把焦点放进侧栏搜索框"
        assert service.sent == [], "/history 不许进模型"
        assert panel.input_text() == "", "/history 执行后输入框要清空"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_new_starts_a_session_and_says_why_when_busy(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _seed_session(panel, "一")
        old = panel.current_session_id()
        panel.set_input_text("/new")
        panel.send_message()
        _pump_deferred()
        assert panel.current_session_id() != old
        assert service.sent == []

        panel._busy = True
        panel.set_input_text("/new")
        panel.send_message()
        _pump_deferred()
        assert panel.new_session_disabled_reason() in panel.state_text()
    finally:
        panel._busy = False
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_stop_and_retry_report_the_real_state(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/stop")
        panel.send_message()
        _pump_deferred()
        assert "没在跑" in panel.state_text()

        panel.set_input_text("/retry")
        panel.send_message()
        _pump_deferred()
        assert "重发" in panel.state_text() or "可以重试" in panel.state_text()
        assert service.sent == [], "没有上一句话时 /retry 不许自己造一条消息"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_help_lists_every_command_from_the_declaration_table(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/help")
        panel.send_message()
        _pump_deferred()
        reply = panel._bubbles[-1].text()
        for spec in commands_mod.BUILTIN_SPECS:
            assert spec.label in reply, f"/help 漏了 {spec.label}"
            assert spec.summary in reply, f"/help 漏了 {spec.label} 的说明"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_model_degrades_honestly_and_writes_nothing(tmp_path):
    """/model 没有现成的切换入口：如实说"这里还不能换"，一个配置键都不许写。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        before = repr(panel.config.data)
        current = str(panel.settings.active_config.model or "")
        panel.set_input_text("/model gpt-5-mini")
        panel.send_message()
        _pump_deferred()
        said = panel.state_text()
        assert current and current in said, said
        assert "设置" in said, said
        assert "还不能" in said or "不会替你改" in said, said
        assert repr(panel.config.data) == before, "/model 不许偷偷改配置"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_attach_goes_through_the_attachment_tray_rules(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    good = tmp_path / "笔记.txt"
    good.write_text("hello", encoding="utf-8")
    bad = tmp_path / "工具.exe"
    bad.write_bytes(b"MZ")
    try:
        panel.set_input_text(f"/attach {good}")
        panel.send_message()
        _pump_deferred()
        assert [p.name for p in panel.attachment_paths] == ["笔记.txt"]
        assert service.sent == [], "/attach 只是挂文件，不进模型"
        assert panel.input_text() == ""

        panel.attachments.clear_attachments()
        panel.set_input_text(f"/attach {bad}")
        panel.send_message()
        _pump_deferred()
        assert panel.attachment_paths == [], "可执行文件必须被既有规则拒掉（不越权）"
        assert panel.attachment_notice_text(), "被拒要说原因"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_attach_without_a_path_opens_the_picker(tmp_path, monkeypatch):
    panel, _service, _cfg = _panel(tmp_path)
    opened: list = []
    monkeypatch.setattr(panel, "choose_attachments", lambda: opened.append(1))
    try:
        panel.set_input_text("/attach")
        panel.send_message()
        _pump_deferred()
        assert opened == [1]
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 6. /clear 的确认
def test_slash_clear_asks_through_the_exec_confirm_card_and_a_cancel_changes_nothing(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _seed_session(panel, "第一句", "第二句")
        before = [m.content for m in panel.session.messages]
        panel.set_input_text("/clear")
        panel.send_message()
        _pump_deferred()

        dialog = wait_for_command_card(panel)
        from pet.chat.exec_confirm import ExecConfirmDialog

        assert isinstance(dialog, ExecConfirmDialog), "危险动作必须复用那张确认卡"
        QTest.mouseClick(dialog.deny_button, Qt.MouseButton.LeftButton)
        wait_for_command_decision(panel)
        assert panel.clear_confirmation_dialog() is None
        _pump_deferred()
        assert [m.content for m in panel.session.messages] == before, "取消之后数据不变"
        assert "没有清空" in panel.state_text()
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_clear_really_empties_after_the_card_is_allowed(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        _seed_session(panel, "第一句", "第二句")
        assert panel.session.messages
        panel.set_input_text("/clear")
        panel.send_message()
        _pump_deferred()

        dialog = wait_for_command_card(panel)
        QTest.mouseClick(dialog.allow_button, Qt.MouseButton.LeftButton)
        wait_for_command_decision(panel)
        assert panel.clear_confirmation_dialog() is None
        _pump_deferred()
        assert list(panel.session.messages) == []
        assert panel._bubbles == []
        reloaded = panel.store.load(
            panel.current_session_id(), session_view.character_id())
        assert reloaded is not None and list(reloaded.messages) == []
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_clear_does_not_ask_when_there_is_nothing_to_clear(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/clear")
        panel.send_message()
        _pump_deferred()
        assert panel.clear_confirmation_dialog() is None
        assert "本来就是空的" in panel.state_text()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_clear_waits_while_a_turn_is_running(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _seed_session(panel, "第一句")
        panel._busy = True
        panel.set_input_text("/clear")
        panel.send_message()
        _pump_deferred()
        assert panel.clear_confirmation_dialog() is None
        assert "先" in panel.state_text()
        assert panel.session.messages
    finally:
        panel._busy = False
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 7. 不进模型 / 不吞输入
def test_an_unknown_command_is_not_run_and_the_original_text_stays(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/nw")
        panel.send_message()
        _pump_deferred()
        assert service.sent == [], "未知命令不许发给模型"
        assert panel.input_text() == "/nw", "原文要逐字留着，用户好照着改"
        assert "没有这个命令" in panel.state_text()
        assert "/new" in panel.state_text(), "要指出最像的那一条"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_path_in_the_middle_of_a_message_is_still_just_text(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("帮我看看 D:/a/b 这个文件")
        panel.send_message()
        _pump_deferred()
        assert len(service.sent) == 1, "正文里的斜杠照原样发出去"
        users = [item for item in panel._bubbles if item.role == "user"]
        assert users and users[-1].text() == "帮我看看 D:/a/b 这个文件"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_bare_slash_on_enter_does_not_send_anything(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/")
        panel.send_message()
        _pump_deferred()
        assert service.sent == [], "只有斜杠时不许把 / 当消息发出去"
        assert panel.slash_palette_open() is True
        assert panel.input_text() == "/"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_retry_never_reparses_commands(tmp_path):
    """重跑上一句是"再来一次对话"，不是"再执行一次命令"。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        session_before = panel.current_session_id()
        panel._send_text("/new", parse_commands=False)
        _pump_deferred()
        assert len(service.sent) == 1, "这个入口必须把文本当成正文发出去"
        assert panel.current_session_id() == session_before, "retry 入口不许再执行 /new"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 8. 视觉与几何
def test_the_palette_sits_above_the_input_and_shares_its_width(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        _open_palette(panel, "/")
        _pump_deferred()
        palette = panel.slash_palette()
        composer_top = panel.composer.mapTo(
            palette.parentWidget(), panel.composer.rect().topLeft())
        area = palette.geometry()
        assert area.width() == panel.composer.width(), "候选面板与输入框同一条边"
        assert area.left() == composer_top.x()
        assert area.bottom() < composer_top.y(), "候选面板要浮在输入框上方"
        assert area.top() >= 0, "不许顶出页面"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_palette_has_no_shadow_and_is_styled_by_the_sheet(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.setStyleSheet(panel.styleSheet())
        palette = panel.slash_palette()
        assert palette.graphicsEffect() is None, "A1 起禁止 QGraphicsDropShadowEffect"
        sheet = panel.styleSheet()
        assert "assistant-slash-palette" in sheet
        assert "assistant-slash-row" in sheet
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_palette_height_follows_the_row_count_and_is_capped(tmp_path):
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/")
        palette = panel.slash_palette()
        full = palette.preferred_height()
        _open_palette(panel, "/mod")
        one = palette.preferred_height()
        assert one < full
        assert full <= (palette_mod.MAX_ROWS * palette_mod.ROW_HEIGHT
                        + len(commands_mod.GROUPS) * palette_mod.GROUP_HEADER_HEIGHT
                        + palette_mod.CHROME_HEIGHT + palette_mod.MAX_ROWS
                        + len(commands_mod.GROUPS) - 1)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 9. 内核新增的帮助正文
def test_render_help_is_declaration_driven():
    text = commands_mod.render_help()
    for spec in commands_mod.BUILTIN_SPECS:
        assert spec.label in text
        assert spec.summary in text
    only = commands_mod.render_help(name="clear")
    assert "/clear" in only and "/history" not in only


# ------------------------------------------------ 10. 本轮：两条新命令 + 声明式可用性
def test_slash_remember_writes_the_same_memory_as_the_text_prefix(tmp_path):
    """/remember 与「记住：…」写的是**同一份记忆、同一条路径**，只是显式命令形态。

    两条都验：命令形态写进去一条；正文前缀形态再写进去一条，两次都在同一个
    `assistant/memory.json` 里 —— 证明它不是另造的一套（复制一份 notes 逻辑的写法会
    悄悄多一个落点，而用户以为是同一件事）。同时钉住三件事：不进模型、输入框清空、
    会话里留的是用户打的那一行（不是合成出来的「记住：…」）。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/remember 我的周报都放桌面")
        panel.send_message()
        _pump_deferred()

        entries = session_view.memory(panel.config).load()
        assert any("我的周报都放桌面" in entry["text"] for entry in entries), entries
        assert service.sent == [], "/remember 不许进模型"
        assert panel.input_text() == ""
        assert "已记下" in panel.state_text(), panel.state_text()
        texts = [message.content for message in panel.session.messages]
        assert "/remember 我的周报都放桌面" in texts, texts

        panel.set_input_text("记住：我习惯用中文")
        panel.send_message()
        _pump_deferred()
        entries = session_view.memory(panel.config).load()
        assert any("我习惯用中文" in entry["text"] for entry in entries), entries
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


@pytest.fixture
def bound_memory_store(monkeypatch):
    """已绑定记忆库：连接当前不可用（provider 返回 None），旧库回退被禁止。"""
    monkeypatch.setattr(memory_binding, "_provider", None)
    monkeypatch.setattr(memory_binding, "_harness_roots", set())
    return memory_binding


@pytest.mark.parametrize("entry", [
    "/remember 周报放桌面",
    "记住：周报放桌面",
])
def test_remember_rejected_when_bound_store_is_unavailable(tmp_path, bound_memory_store, entry):
    """已绑定新记忆库且拒写旧库：创建被拒时气泡与状态都不报成功，库里无新项。"""
    panel, service, cfg = _panel(tmp_path)
    bound_memory_store.use_provider(lambda: None, config_dir=cfg.dir)
    try:
        assert session_view.memory(cfg).load() == []
        panel.set_input_text(entry)
        panel.send_message()
        _pump_deferred()

        assert session_view.memory(cfg).load() == [], "被拒写入不许留下任何条目"
        assert not session_view.memory_path_for(cfg).exists(), "禁止回退写旧库文件"
        bubble = panel._bubbles[-1].text()
        assert "已记下" not in bubble and "我记住了" not in bubble, bubble
        assert "记忆服务暂不可用" in bubble, bubble
        state = panel.state_text()
        assert "已记下" not in state, state
        assert "没记下" in state, state
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_remember_duplicate_reports_already_known_neutrally(tmp_path):
    """重复写入显示「本来就记得」中性状态：既不报成功，也不误报「没记下」。"""
    panel, service, cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/remember 我的周报都放桌面")
        panel.send_message()
        _pump_deferred()
        assert "已记下" in panel.state_text(), panel.state_text()
        assert "我记住了" in panel._bubbles[-1].text(), panel._bubbles[-1].text()
        assert len(session_view.memory(cfg).load()) == 1

        for duplicate in ("/remember 我的周报都放桌面", "记住：我的周报都放桌面"):
            panel.set_input_text(duplicate)
            panel.send_message()
            _pump_deferred()
            assert len(session_view.memory(cfg).load()) == 1, "重复项不许新增条目"
            bubble = panel._bubbles[-1].text()
            assert "本来就记得" in bubble, bubble
            state = panel.state_text()
            assert "本来就记得" in state, state
            assert "已记下" not in state, state
            assert "没记下" not in state, state
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_remember_without_a_body_writes_nothing(tmp_path):
    """`/remember` 光杆一条：说清怎么写，一个字节都不写进记忆。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        before = repr(session_view.memory(panel.config).load())
        panel.set_input_text("/remember")
        panel.send_message()
        _pump_deferred()
        assert repr(session_view.memory(panel.config).load()) == before, "空参数不许写记忆"
        assert "要记什么" in panel.state_text(), panel.state_text()
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_workspace_reports_the_write_root_and_writes_nothing(tmp_path):
    """/workspace 是一句**只读回执**：说清写文件落在哪、去哪儿改，不假装跳转。

    为什么不给"跳到设置页那一行"：设置页只有 `activate()` 与 `section_titles()`，
    **没有**按行定位的入口（`pet/assistant/settings.py`）——造一个深链是新机制，
    还会在"抽屉懒建 / 草稿未保存"两个既有语义上开新口子。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        root = tmp_path / "写这里"
        panel.config.data["chat_agent_write_root"] = str(root)
        before = repr(panel.config.data)
        panel.set_input_text("/workspace")
        panel.send_message()
        _pump_deferred()
        said = panel.state_text()
        assert str(root) in said, said
        assert "顶栏" in said and "工作区" in said, said
        assert "位置 › 写入目录" not in said, said
        assert repr(panel.config.data) == before, "/workspace 一个配置键都不许写"
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_slash_workspace_says_so_when_write_is_disabled(tmp_path):
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.config.set("chat_agent_write_enabled", False)
        before = repr(panel.config.data)
        panel.set_input_text("/workspace")
        panel.send_message()
        _pump_deferred()
        said = panel.state_text()
        assert "只读" in said or "关闭" in said, said
        assert repr(panel.config.data) == before
        assert service.sent == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_an_unavailable_command_greys_out_and_enter_explains_instead_of_running(tmp_path):
    """`available` 说"现在用不了" → 候选灰掉，**但仍然可点可回车**：点了说原因。

    不改成"灰了就点不动"：那样用户不知道为什么点不动，比现在更差（`SLASH-UI` §3.10-1
    已经定了"点了会说原因，不会静默失败"）。本批只是把原因从回调里搬到声明里。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        _seed_session(panel, "一")
        old = panel.current_session_id()

        panel.set_input_text("/")
        _pump_deferred()
        rows = {row.candidate().name: row for row in _rows(panel)}
        assert len(rows) == len(commands_mod.BUILTIN_SPECS)
        assert sorted(name for name, row in rows.items()
                      if row.property("unavailable")) == ["expert", "workflow"], (
            "空闲时只有没有运行时的 /expert /workflow 是灰的")

        panel._busy = True
        panel._sync_slash_palette(force=True)
        _pump_deferred()
        rows = {row.candidate().name: row for row in _rows(panel)}
        greyed = sorted(name for name, row in rows.items() if row.property("unavailable"))
        assert greyed == ["compact", "expert", "new", "resume", "workflow"], (
            f"忙时该灰掉 /new /resume /compact 与两条常灰命令，实际：{greyed}")
        assert rows["new"].summary_label.text() == rows["new"].candidate().disabled
        assert "还在运行" in rows["new"].summary_label.text()
        # 灰显真的落到了样式表上（不是只设了个属性）：这条规则被删掉时这里就红，
        # 而行在视觉上会悄悄退回"和别的一样"（截图取色证据见报告 §3）。
        assert 'assistant-slash-row[unavailable="true"]' in panel.styleSheet()

        palette = panel.slash_palette()
        palette.select(list(rows).index("new"))
        _press(panel.input, Qt.Key.Key_Return)

        assert panel.current_session_id() == old, "灰掉的命令不许真的执行"
        assert panel.new_session_disabled_reason() in panel.state_text()
        assert service.sent == []
    finally:
        panel._busy = False
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_dispatch_hands_the_command_state_to_the_kernel(tmp_path, monkeypatch):
    """派发那一步**真的**把 state 交给了内核（不是只有候选面板知道忙不忙）。

    为什么单独一条：`/new` 的回调自己也判忙（`new_session_disabled_reason()`），所以
    "Enter 之后没有新建会话"这件事**在 state 完全没传的时候也成立**——只靠那条断言，
    摘掉 `state=self._command_state()` 照样绿（本批实测：摘掉后
    `test_an_unavailable_command_greys_out_...` 仍 1 passed）。接线必须有它自己的判据，
    否则"声明式可用性"退回成"回调里读"，也就是本批要消除的那个状态。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        registry = panel.command_registry()
        seen: list = []
        original = registry.invoke

        def recording(parsed, **kwargs):
            seen.append(kwargs.get("state"))
            return original(parsed, **kwargs)

        monkeypatch.setattr(registry, "invoke", recording)
        panel._busy = True
        panel.set_input_text("/new")
        panel.send_message()
        _pump_deferred()

        assert seen, "派发没有走到内核"
        state = seen[-1]
        assert isinstance(state, commands_mod.CommandState), state
        assert state.busy is True, "面板必须把「这一轮在跑」交给内核"
    finally:
        panel._busy = False
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_palette_cap_covers_every_declared_command():
    """上限必须**等于**声明表长度：少了会把最后几条挤出清单，多了就是一条死上限。

    `MAX_ROWS` 只是上限，窗口矮的时候仍由 `_palette_max_rows` 按可用高度收行
    （"面板不许比窗口高"一个字都没松）。这条判据是 `MAX_ROWS` 注释里承诺过、
    但在此之前**没有机器判据**的那一条。
    """
    assert palette_mod.MAX_ROWS == len(commands_mod.BUILTIN_SPECS), (
        f"MAX_ROWS={palette_mod.MAX_ROWS}，声明表 {len(commands_mod.BUILTIN_SPECS)} 条")


def test_the_busy_reason_copy_is_one_string_for_the_palette_and_the_header():
    """候选行灰掉的理由与「新对话」按钮的 tooltip 是**同一句话**（一份文案两处用）。"""
    assert asst_panel.BUSY_NEW_SESSION_REASON == commands_mod.BUSY_NEW_SESSION_REASON_COPY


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


def test_a_chinese_ime_comma_commit_still_opens_the_palette(tmp_path):
    """中文标点模式下 `/` 键打出来的是 `、`（U+3001），面板照样要开。

    真机观测（`H0-W75-G5-LEGACY-14` 第 2 项）：微软拼音中文模式下真按 `/`，输入框
    得到 `、`，候选面板元素数 **0**——中文用户必须先切英文才用得上命令。判据只看
    "第一个字符是不是斜杠"，而这一条路里根本没有斜杠。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.input.setFocus()

        _ime_commit(panel.input, "、")
        assert panel.input_text() == "/", (
            f"输入法标点要换回半角斜杠（否则框里那一个字和将要执行的命令对不上）："
            f"{panel.input_text()!r}")
        assert panel.slash_palette_open() is True, "中文输入法下打 / 必须能开候选面板"
        names = [row.candidate().name for row in _rows(panel)]
        expected = _grouped_names()
        assert names and names == expected[:len(names)], (
            f"候选行必须是分组清单的开头那几条（行数按可用高度收）：{names!r}")
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_slash_key_is_claimed_while_the_ime_would_map_it_to_a_comma(tmp_path):
    """键层：输入区空着时按 `/`，**按键本身**就是命令触发（不等输入法决定打出什么字）。

    与上一条是同一个缺陷的两层：Qt 在 Windows 上把 WM_KEYDOWN 也交给控件，而 `text()`
    已经是输入法映射过的 `、`。这一层直接认键，框里落的永远是半角斜杠。
    """
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.resize(940, 680)
        panel.show()
        _pump_deferred()
        panel.input.setFocus()
        _key(panel.input, Qt.Key.Key_Slash, "、")
        _pump_deferred()
        assert panel.input_text() == "/", panel.input_text()
        assert panel.slash_palette_open() is True
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_fullwidth_slash_also_opens_the_palette(tmp_path):
    """全角 `／` 与半角 `/` 都是触发符（同一个符号的两种输入）。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("\uff0f")
        _pump_deferred()
        assert panel.slash_palette_open() is True
        panel.set_input_text("\uff0fnew")
        _pump_deferred()
        rows = [row.candidate().name for row in _rows(panel)]
        assert rows and rows[0] == "new", rows
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_a_comma_or_a_slash_inside_the_text_is_still_just_text(tmp_path):
    """正文里出现的 `/` 与 `、` 一律是正文：不做命令、不弹面板、原样发出去。

    这是"中文模式下能打出面板"的另一半红线——放宽触发符之后，**中文正文一句都不许
    被误判**（`苹果、梨` 开头的那个字后面跟着正文，`今天/明天` 的斜杠在中间）。
    """
    panel, service, _cfg = _panel(tmp_path)
    try:
        for text in ("今天/明天 都要", "苹果、梨、香蕉"):
            panel.set_input_text(text)
            _pump_deferred()
            assert panel.slash_palette_open() is False, f"正文被当成命令了：{text!r}"

        panel.set_input_text("苹果、梨")
        panel.send_message()
        _pump_deferred()
        assert len(service.sent) == 1, "带顿号的正文要照原样发出去，不许被命令通道吃掉"
        users = [item for item in panel._bubbles if item.role == "user"]
        assert users[-1].text() == "苹果、梨"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_the_command_parser_still_only_accepts_the_two_slash_characters():
    """`、` 只是**面板**的触发符，不是命令标记：内核只认 `/` 与 `／`。

    两边刻意不同：把 `、` 也写进解析器，等于让"以顿号开头的正文"变成一条认不出的
    命令（`没执行：没有这个命令`），用户那句话就发不出去了。
    """
    assert commands_mod.SLASHES == ("/", "\uff0f")
    assert commands_mod.parse_input("、new").is_command is False
    assert commands_mod.parse_input("\uff0fnew").is_command is True


def test_the_slash_key_hook_stays_off_under_composition_text_and_modifiers():
    """键层的三条"不许抢"逐条钉住（它们是这个修复最容易伤到人的地方）。

    组合态：那一刻 `/` 可能只是输入法正在打的符号；已有正文：`今天/明天` 里那个斜杠是
    正文；Ctrl/Alt/Meta：那是别处的快捷键。空白的输入区仍然算空（用户先敲了空格）。
    """
    from pet.assistant import slash_trigger as trigger_mod

    class _Event:
        def __init__(self, key, text, mods=Qt.KeyboardModifier.NoModifier):
            self._key, self._text, self._mods = key, text, mods

        def key(self):
            return self._key

        def text(self):
            return self._text

        def modifiers(self):
            return self._mods

    slash = Qt.Key.Key_Slash
    claim = trigger_mod.claims_slash_key
    assert claim(_Event(slash, "/"), composing=False, text="") is True
    assert claim(_Event(slash, "、"), composing=False, text="") is True
    assert claim(_Event(slash, "、"), composing=False, text="   ") is True
    assert claim(_Event(slash, "、"), composing=True, text="") is False, "组合态里一个键都不抢"
    assert claim(_Event(slash, "、"), composing=False, text="今天") is False, "正文里的斜杠是正文"
    assert claim(_Event(slash, "/", Qt.KeyboardModifier.ControlModifier),
                 composing=False, text="") is False, "Ctrl+/ 是别处的快捷键"
    assert claim(_Event(Qt.Key.Key_A, "a"), composing=False, text="") is False


def test_an_ime_comma_with_an_argument_becomes_a_halfwidth_command(tmp_path):
    """`、attach C:/a` → 半角 `/attach C:/a`：参数段不弹候选，但那个符号照样换回半角。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("、attach C:/a")
        _pump_deferred()
        assert panel.input_text() == "/attach C:/a", panel.input_text()
        assert panel.slash_palette_open() is False, "进了参数段就不该再弹候选"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_an_ime_comma_query_narrows_the_candidates_like_a_slash(tmp_path):
    """`、ne` 与 `/ne` 走同一条候选过滤（中文输入法用户的第二条路）。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("、ne")
        _pump_deferred()
        assert panel.input_text() == "/ne", panel.input_text()
        rows = [row.candidate().name for row in _rows(panel)]
        assert "new" in rows, rows
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------ 2c. IME 顿号只在命中命令时才规范化
def test_ime_comma_only_normalises_when_a_declared_command_matches():
    """行首顿号只有在后面能匹配到声明的命令名/别名时才换回半角斜杠。

    `、今天开会` 是普通正文：换成 `/今天开会` 会被当成未知命令吃掉（旧缺陷）。
    """
    from pet.assistant import slash_trigger as trigger_mod

    assert trigger_mod.canonical_text("、今天开会") == "、今天开会"
    assert trigger_mod.canonical_text("、苹果、梨") == "、苹果、梨"
    assert trigger_mod.canonical_text("、new") == "/new"
    assert trigger_mod.canonical_text("、ne") == "/ne"
    assert trigger_mod.canonical_text("、新对话") == "/新对话"
    assert trigger_mod.canonical_text("、attach C:/a") == "/attach C:/a"
    assert trigger_mod.canonical_text("、") == "/"
    assert trigger_mod.trigger_query("、今天开会") is None
    assert trigger_mod.trigger_query("、苹果、梨") is None
    assert trigger_mod.trigger_query("、ne") == "ne"


def test_an_ime_comma_sentence_is_kept_verbatim_and_sent_as_text(tmp_path):
    """中文输入法打出的行首顿号 + 普通句子：输入框原文保留，正常发给模型。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("、今天开会")
        _pump_deferred()
        assert panel.input_text() == "、今天开会", panel.input_text()
        assert panel.slash_palette_open() is False
        panel.send_message()
        _pump_deferred()
        assert len(service.sent) == 1, "行首顿号正文必须原样发出去"
        users = [item for item in panel._bubbles if item.role == "user"]
        assert users[-1].text() == "、今天开会"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------ 2d. 候选行签名覆盖展示内容
def test_the_palette_refreshes_highlight_spans_when_names_stay_the_same():
    """候选集合相同、高亮区间变了（/mo → /mod）也必须重画行。"""
    palette = palette_mod.SlashPalette()
    try:
        before = commands_mod.suggest("mo")
        after = commands_mod.suggest("mod")
        assert [c.name for c in before] == [c.name for c in after] == ["model", "mode"]
        assert before[0].spans != after[0].spans

        palette.set_candidates(before)
        row = palette.row_widgets()[0]
        first = row.name_label.text()
        assert ">mo</span>" in first, first

        palette.set_candidates(after)
        again = palette.row_widgets()[0]
        assert again is row, "同一候选行仍复用"
        second = row.name_label.text()
        assert second != first
        assert ">mod</span>" in second, second
        assert row.candidate().spans == ((1, 4),)
    finally:
        palette.deleteLater()


def test_the_palette_refreshes_alias_highlight_when_alias_match_changes():
    """别名候选同样按完整展示签名刷新（`清` → `清空` 换了命中词与区间）。"""
    palette = palette_mod.SlashPalette()
    try:
        before = commands_mod.suggest("清")
        after = commands_mod.suggest("清空")
        assert before[0].alias == "清空对话" and after[0].alias == "清空"
        assert before[0].alias_spans != after[0].alias_spans

        palette.set_candidates(before)
        row = palette.row_widgets()[0]
        first = row.alias_label.text()
        assert "别名" in first and ">清</span>" in first, first

        palette.set_candidates(after)
        second = row.alias_label.text()
        assert second != first
        assert ">清空</span>" in second, second
        assert row.candidate().alias == "清空"
    finally:
        palette.deleteLater()


# ------------------------------------------------ 2e. 必填参数、保留输入与忙闲刷新
def test_enter_on_a_required_argument_command_only_completes(tmp_path):
    """ARG_REQUIRED 候选上按 Enter 只补全成 `completion_text`，不发送也不关闭成执行。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.show()
        _pump_deferred()
        _open_palette(panel, "/bt")
        spec = commands_mod.DEFAULT_REGISTRY.get("btw")
        assert [row.candidate().name for row in _rows(panel)] == ["btw"]
        _press(panel.input, Qt.Key.Key_Return)
        assert panel.input_text() == spec.completion_text == "/btw "
        assert panel.slash_palette_open() is False
        assert service.sent == [], "Enter 只补全，不替用户发送"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_needs_argument_preserves_original_input_and_reports_local_usage(tmp_path):
    """`/btw` 空参：本地 Usage、零模型、输入区原文保留，旁路栏不凭空出结果。"""
    panel, service, _cfg = _panel(tmp_path)
    try:
        panel.set_input_text("/btw")
        panel.send_message()
        _pump_deferred()
        assert panel.input_text() == "/btw", "缺必填参数时不执行，原文留给用户补"
        assert panel.state_text() == center_mod.USAGE_TEXT
        assert service.sent == []
        assert panel.side_question_ui.panel.result() is None
        assert panel.slash_palette_open() is False

        panel.set_input_text("/btw   ")
        panel.send_message()
        _pump_deferred()
        assert panel.input_text() == "/btw   ", "连空白也要原样保留"
        assert panel.state_text() == center_mod.USAGE_TEXT
        assert panel.slash_palette_open() is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def test_busy_change_refreshes_an_open_palette_without_another_keypress(tmp_path):
    """忙闲切换时开着的候选面板立刻刷新灰显（/new 的 unavailable 与理由）。"""
    panel, _service, _cfg = _panel(tmp_path)
    try:
        _open_palette(panel, "/")
        rows = {row.candidate().name: row for row in _rows(panel)}
        assert rows["new"].property("unavailable") is False
        panel._set_busy(True)
        _pump_deferred()
        assert panel.slash_palette_open() is True
        rows = {row.candidate().name: row for row in _rows(panel)}
        assert rows["new"].property("unavailable") is True
        assert rows["new"].candidate().disabled == commands_mod.BUSY_NEW_SESSION_REASON_COPY
        assert commands_mod.BUSY_NEW_SESSION_REASON_COPY in rows["new"].summary_label.text()
        panel._set_busy(False)
        _pump_deferred()
        rows = {row.candidate().name: row for row in _rows(panel)}
        assert rows["new"].property("unavailable") is False
    finally:
        panel._busy = False
        panel.close()
        panel.deleteLater()
        _pump_deferred()
