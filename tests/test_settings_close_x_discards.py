# -*- coding: utf-8 -*-
"""右上角 X = **不保存**（2026-11-30 用户口径）；「保存并退出」与 Esc 一字不改。

用户原话：「右上角 x 出去不保存，但会给提醒」——顺手把旧语义钉死在这里：

1. 有未保存改动 → 先提醒一次（「继续编辑」是默认钮也是 Esc 钮，「仍然退出」只由明确
   点击触发），选退出则**一个字节都不写盘**；
2. 没有未保存改动 → 直接关，**不弹**任何框；
3. 用户在提醒里选「继续编辑」→ 窗口留着、草稿留着，下一次关闭必须**再问一遍**；
4. 程序化关闭（退出收尾的 ``closeAllWindows``、产品自己的 ``close()``）不是"点了 X"，
   照旧落盘——这条是"其它关闭路径保持现状"的可判红断言。

脏检查的唯一判据是 ``settings_close_flow.has_unsaved_changes``（构造期末尾记下的表单
基线 vs 控件现值），这里不另造标记。

``spontaneous`` 为什么在用例里被替换：``offscreen`` 平台没有窗口管理器，造不出窗口系统
发起的关闭事件（``QWidget.close()`` 恒为非 spontaneous）。真实映射已在 Windows 实机
探针上确认——向窗口 ``PostMessage(WM_CLOSE)``，``closeEvent`` 里 ``spontaneous() is
True``（记录见 ``.scratch/a3-close-2026-11-30/NOTES.md``），所以这里只替换
``is_user_close`` 这一个判据，产品构造（框本体/按钮/默认钮）全是真的。
"""
from __future__ import annotations

import pytest

from pet import settings_close_flow
from pet.config import Config
import sys

OPACITY = "pet_opacity"


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _dialog(tmp_path):
    from pet.modern_settings_dialog import ModernSettingsDialog

    return ModernSettingsDialog(
        Config(base=tmp_path), include_ai=False, standalone=True)


def _disk_opacity(tmp_path):
    return Config(base=tmp_path).get(OPACITY)


def _drop(dialog) -> None:
    """收尾：对话框带 WA_DeleteOnClose，被真关掉时 C++ 对象当场销毁（判活着再删）。"""
    import shiboken6

    if shiboken6.isValid(dialog):
        dialog.deleteLater()


def _closed_watch(dialog) -> list:
    """记下"真的关掉了"（对话框带 ``WA_DeleteOnClose``：关掉后读 ``isVisible`` 会炸）。"""
    from PySide6.QtWidgets import QDialog

    closed: list = []
    dialog.finished.connect(
        lambda code: closed.append(int(code) == int(QDialog.DialogCode.Rejected)))
    return closed


def _as_user_x(monkeypatch) -> None:
    """把"这是用户点的 X"这一判据置真（理由见模块 docstring）。"""
    monkeypatch.setattr(settings_close_flow, "is_user_close", lambda event: True)


def _answer(monkeypatch, *, exit_anyway: bool, seen: list) -> None:
    """替掉 exec：框本体走**产品真实构造**（文案/按钮/默认钮都是真的）。"""
    def answer(parent) -> bool:
        box, keep, leave = settings_close_flow.build_unsaved_box(parent)
        try:
            # 框用完即删（``deleteLater``），所以这里只留字符串与"哪个是默认钮"的结论：
            # 攒着控件引用去 assert，事件循环一转就变成"Internal C++ object deleted"。
            seen.append({
                "title": box.windowTitle(),
                "text": box.text(),
                "info": box.informativeText(),
                "keep_label": keep.text(),
                "exit_label": leave.text(),
                "default_is_keep": box.defaultButton() is keep,
                "escape_is_keep": box.escapeButton() is keep,
            })
        finally:
            box.deleteLater()
        return exit_anyway

    monkeypatch.setattr(settings_close_flow, "confirm_exit_without_saving", answer)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS offscreen 对话框标题或提示文本读取差异")
def test_x_discards_a_dirty_form_and_asks_exactly_once(tmp_path, app, monkeypatch):
    """脏改动 → 点 X → 提醒一次、**不写盘**、窗口照常关。"""
    dialog = _dialog(tmp_path)
    before = _disk_opacity(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes: list = []
    real_write = dialog._write_config

    def counted():
        writes.append(1)
        return real_write()

    monkeypatch.setattr(dialog, "_write_config", counted)
    closed = _closed_watch(dialog)           # 关掉后 C++ 对象已销毁，只能看信号
    dialog.show()
    app.processEvents()
    try:
        assert settings_close_flow.has_unsaved_changes(dialog) is False, (
            "刚打开、什么都没动：基线成立，不是脏的")
        dialog.pet_opacity_spin.setValue(37)
        assert settings_close_flow.has_unsaved_changes(dialog) is True, (
            "改了控件却读不出脏改动 = 脏检查本身失效")

        dialog.close()                       # closeEvent（判据已置为"用户点的 X"）
        app.processEvents()

        assert len(seen) == 1, "有未保存改动必须先提醒一次"
        assert seen[0]["title"] == settings_close_flow.UNSAVED_TITLE
        assert seen[0]["text"] == settings_close_flow.UNSAVED_HEADLINE
        assert "没有保存" not in seen[0]["info"]
        assert seen[0]["keep_label"] == settings_close_flow.KEEP_LABEL
        assert seen[0]["exit_label"] == settings_close_flow.EXIT_ANYWAY_LABEL
        assert seen[0]["default_is_keep"] is True, "默认钮必须是非破坏性的那支"
        assert seen[0]["escape_is_keep"] is True, "Esc 也必须落回继续编辑"
        assert writes == [], "X 不保存：落盘一步都不许走"
        assert _disk_opacity(tmp_path) == before, "磁盘上的设置必须保持原样"
        assert closed == [True], "选「仍然退出」就得真的关掉（只 finalize 一次）"
    finally:
        _drop(dialog)


def test_x_on_a_clean_form_closes_without_asking(tmp_path, app, monkeypatch):
    """没有未保存改动 → 直接关，不提醒、也不写盘。"""
    dialog = _dialog(tmp_path)
    before = _disk_opacity(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes: list = []
    monkeypatch.setattr(dialog, "_write_config", lambda: writes.append(1) or True)
    closed = _closed_watch(dialog)
    dialog.show()
    app.processEvents()
    try:
        dialog.close()
        app.processEvents()
        assert seen == [], "没改动就不该打扰用户"
        assert writes == []
        assert _disk_opacity(tmp_path) == before
        assert closed == [True]
    finally:
        _drop(dialog)


def test_keep_editing_keeps_the_window_and_asks_again_next_time(tmp_path, app, monkeypatch):
    """选「继续编辑」→ 窗口留着、草稿留着；下次点 X 必须再问一遍（不记决定）。"""
    dialog = _dialog(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=False, seen=seen)
    writes: list = []
    monkeypatch.setattr(dialog, "_write_config", lambda: writes.append(1) or True)
    dialog.show()
    app.processEvents()
    try:
        dialog.pet_opacity_spin.setValue(37)
        dialog.close()
        app.processEvents()
        assert len(seen) == 1
        assert dialog.isVisible() is True, "「继续编辑」不许把窗口关掉"
        assert dialog.pet_opacity_spin.value() == 37, "草稿一个字节都不许丢"
        assert getattr(dialog, "_close_decided", False) is False, (
            "选了继续编辑就不许记下关闭决定，否则下一次关窗会静默丢草稿")

        dialog.close()
        app.processEvents()
        assert len(seen) == 2, "第二次点 X 必须重新提醒"
        assert writes == []
    finally:
        _drop(dialog)


def test_programmatic_close_still_saves(tmp_path, app, monkeypatch):
    """程序化关闭（``closeAllWindows`` / ``close()``）不是点 X：照旧落盘。

    这是"其它关闭路径保持现状"的可判红断言：去掉 ``is_user_close`` 这道分流，它就会跟
    X 一起变成"只关不存"。
    """
    from PySide6.QtGui import QCloseEvent

    assert settings_close_flow.is_user_close(QCloseEvent()) is False, (
        "程序化关闭事件不带 spontaneous，不该被当成用户点的 X")

    dialog = _dialog(tmp_path)
    seen: list = []
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    closed = _closed_watch(dialog)
    dialog.show()
    app.processEvents()
    try:
        dialog.pet_opacity_spin.setValue(37)
        dialog.close()                       # 真按规划：is_user_close 未替换
        app.processEvents()
        assert seen == [], "程序化关闭不许弹提醒"
        assert _disk_opacity(tmp_path) == 37, "程序化关闭照旧保存"
        assert closed == [True]
    finally:
        _drop(dialog)


def test_escape_still_saves(tmp_path, app, monkeypatch):
    """Esc（``reject``）语义一字未改：照旧落盘再关。"""
    dialog = _dialog(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)                  # 连"用户点的 X"置真也不许影响 Esc
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    try:
        dialog.pet_opacity_spin.setValue(37)
        dialog.reject()
        app.processEvents()
        assert seen == [], "Esc 不走提醒"
        assert _disk_opacity(tmp_path) == 37, "Esc 照旧落盘"
    finally:
        _drop(dialog)
