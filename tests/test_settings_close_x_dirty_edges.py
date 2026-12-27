# -*- coding: utf-8 -*-
"""右上角 X 脏判据的两处边界（2026-11-30 边界补丁）：结构编辑器要算脏、异步回填不许冒充脏。

两条都钉在**唯一**判据 ``settings_close_flow.has_unsaved_changes`` 上，不另造脏标记。

1. **漏提醒（数据丢失风险）**：菜单布局树 / 快捷启动 / 台词编辑器的值不在普通控件状态
   里——``_write_config`` 读的是 ``MenuLayoutEditor.value()``、``QuickLaunchEditor.apps()``
   与 ``_dialogue_scope_buffer``。改了它们再点 X，旧判据读不出脏 ⇒ 改动被丢弃却一句不
   提醒。判据现在按这三处**保存时真正读的那份值**比对；用例的形状是"改了 → 提醒一次 +
   磁盘一个字节都没写"与"没改 → 不提醒"。
2. **误报（体验噪音）**：上屏后异步回填的行（余额档位、模型列表这类）把条目表重排一遍，
   序号跟着变而保存值没动；旧判据把 ``(序号, currentData)`` 一起比，于是没改过也提醒。
   判据现在只认保存值（``currentData`` + 显示文案），序号与条目表不进判据。

形状说明（为什么不 ``time.sleep``）：回填在这里是**同步模拟**的一次"条目表整个重建 +
选中值不变"，与后台查询回来后重填下拉是同一形状；判据本身是同步的，不需要等任何异步，
用例只显式调用产品自己的入口。
"""
from __future__ import annotations

import pytest

from pet import settings_close_flow
from pet.config import Config
from tests.test_settings_close_x_discards import (
    _answer,
    _as_user_x,
    _closed_watch,
    _disk_opacity,
    _drop,
)
import sys

OPACITY = "pet_opacity"


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _dialog(tmp_path, *, include_ai: bool = False):
    from pet.modern_settings_dialog import ModernSettingsDialog

    return ModernSettingsDialog(
        Config(base=tmp_path), include_ai=include_ai, standalone=True)


def _writes_spy(monkeypatch, dialog) -> list:
    """记下"落盘这一步走没走"（X 语义 = 一个字节都不写）。"""
    writes: list = []
    real_write = dialog._write_config

    def counted():
        writes.append(1)
        return real_write()

    monkeypatch.setattr(dialog, "_write_config", counted)
    return writes


def _controls_only_dirty(dialog) -> bool:
    """旧判据（只比普通值控件）会怎么答——用来证明"漏提醒"确实存在。"""
    baseline = getattr(dialog, settings_close_flow.FORM_BASELINE_ATTR)
    for key, state in baseline.items():
        if key is settings_close_flow._STRUCTURAL_KEY:
            continue
        current = settings_close_flow._control_state(key)
        if current is not settings_close_flow._NOT_TRACKED and current != state:
            return True
    return False


def _refill(select, *, extra_first=None) -> None:
    """模拟上屏后的异步回填：条目表整个重建，选中值保持不动。

    ``extra_first`` = 远端清单先到、本地那几项被顶到后面去（真实情形：条目插在当前项
    之前，序号变了、``currentData()`` 没变）。
    """
    items = [(select.itemText(index), select.itemData(index))
             for index in range(select.count())]
    selected = select.currentData()
    blocked = select.blockSignals(True)
    try:
        select.clear()
        if extra_first is not None:
            select.addItem(*extra_first)
        for text, data in items:
            select.addItem(text, data)
        select.setCurrentData(selected)
    finally:
        select.blockSignals(blocked)


# ------------------------------------------------ 缺陷 1：结构编辑器漏提醒
@pytest.mark.skipif(sys.platform == "darwin", reason="macOS offscreen 对话框标题或提示文本读取差异")
def test_menu_layout_edit_is_reminded_and_discarded_without_writing(
        tmp_path, app, monkeypatch):
    """改了菜单布局树 → 点 X 必须提醒一次；选退出则丢弃、**不写盘**。"""
    dialog = _dialog(tmp_path)
    before = _disk_opacity(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes = _writes_spy(monkeypatch, dialog)
    closed = _closed_watch(dialog)
    dialog.show()
    app.processEvents()
    try:
        assert settings_close_flow.has_unsaved_changes(dialog) is False, (
            "刚打开、什么都还没动：布局树与基线同源，不是脏的")
        dialog.menu_layout_editor.set_item_alias("modern_settings", "我改过的别名")
        assert settings_close_flow.has_unsaved_changes(dialog) is True, (
            "改了菜单布局树却读不出脏 = 改动会被静默丢弃（本用例的判红点）")

        dialog.close()
        app.processEvents()

        assert len(seen) == 1, "改了布局树必须先提醒一次"
        assert seen[0]["title"] == settings_close_flow.UNSAVED_TITLE
        assert writes == [], "X 不保存：落盘一步都不许走"
        assert _disk_opacity(tmp_path) == before, "磁盘上的设置必须保持原样"
        assert closed == [True]
    finally:
        _drop(dialog)


def test_quick_launch_edit_is_reminded_and_discarded_without_writing(
        tmp_path, app, monkeypatch):
    """快捷启动加了/删了一个应用 → 点 X 必须提醒一次、不写盘。"""
    dialog = _dialog(tmp_path)
    before = _disk_opacity(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes = _writes_spy(monkeypatch, dialog)
    closed = _closed_watch(dialog)
    dialog.show()
    app.processEvents()
    try:
        editor = dialog.quick_launch_editor
        assert settings_close_flow.has_unsaved_changes(dialog) is False
        count = len(editor.apps())
        editor.add_app({"kind": "default_browser", "name": "浏览器"})
        assert len(editor.apps()) == count + 1
        assert settings_close_flow.has_unsaved_changes(dialog) is True, (
            "改了快捷启动却读不出脏 = 改动会被静默丢弃（本用例的判红点）")

        dialog.close()
        app.processEvents()

        assert len(seen) == 1, "改了快捷启动必须先提醒一次"
        assert writes == []
        assert _disk_opacity(tmp_path) == before
        assert closed == [True]
    finally:
        _drop(dialog)


def test_dialogue_edit_flushed_into_another_layer_is_reminded(
        tmp_path, app, monkeypatch):
    """在 Agent 专属层改一句、切回全局层再点 X：编辑框已回到基线文本，改动只剩
    scope 缓冲里那一份——旧判据在这里读不出脏，丢弃它就是静默丢内容。"""
    dialog = _dialog(tmp_path)
    before = _disk_opacity(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes = _writes_spy(monkeypatch, dialog)
    closed = _closed_watch(dialog)
    dialog.show()
    app.processEvents()
    try:
        select = dialog.dialogue_scope_select
        assert select.findData("dsh") >= 0, "夹具里应当有 DSH 专属层"
        select.setCurrentData("dsh")
        assert dialog._dialogue_scope == "dsh"
        key = next(iter(dialog.dialogue_phrase_edits))
        dialog.dialogue_phrase_edits[key].setPlainText("改过的台词")
        select.setCurrentData("")             # 切回全局层：编辑框载回全局文本
        assert dialog.dialogue_phrase_edits[key].toPlainText() != "改过的台词"
        assert _controls_only_dirty(dialog) is False, (
            "旧判据（只比控件）此时读到的是「没改过」——漏提醒的来源就在这里")
        assert settings_close_flow.has_unsaved_changes(dialog) is True, (
            "改动还在 scope 缓冲里（保存时会写进 dialogue_phrases），必须算脏")

        dialog.close()
        app.processEvents()

        assert len(seen) == 1, "改了台词必须先提醒一次"
        assert writes == []
        assert _disk_opacity(tmp_path) == before
        assert closed == [True]
    finally:
        _drop(dialog)


def test_untouched_structure_editors_do_not_ask(tmp_path, app, monkeypatch):
    """对照：三处编辑器都没动 → 关窗不提醒、也不写盘（结构基线不许自己造脏）。"""
    dialog = _dialog(tmp_path)
    before = _disk_opacity(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes = _writes_spy(monkeypatch, dialog)
    closed = _closed_watch(dialog)
    dialog.show()
    app.processEvents()
    try:
        assert settings_close_flow.has_unsaved_changes(dialog) is False, (
            "构造期填好的三处编辑器与基线同源，上屏后也不许变成脏的")
        dialog.close()
        app.processEvents()
        assert seen == [], "没改动就不该打扰用户"
        assert writes == []
        assert _disk_opacity(tmp_path) == before
        assert closed == [True]
    finally:
        _drop(dialog)


# ------------------------------------------------ 缺陷 2：异步回填造误报
def test_async_refill_of_the_balance_tier_select_is_not_a_change(
        tmp_path, app, monkeypatch):
    """余额档位下拉被后台回填重排（序号变了、选中值没变）→ 不许提醒。"""
    dialog = _dialog(tmp_path, include_ai=True)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes = _writes_spy(monkeypatch, dialog)
    closed = _closed_watch(dialog)
    dialog.show()
    app.processEvents()
    try:
        select = dialog.balance_tier_mode_select
        assert select is not None, "include_ai 形态才有余额档位下拉"
        selected = select.currentData()
        index_before = select.currentIndex()
        assert settings_close_flow.has_unsaved_changes(dialog) is False

        _refill(select, extra_first=("回填占位", "__refill_placeholder__"))
        assert select.currentIndex() == index_before + 1, "回填把条目插到了当前项之前"
        assert select.currentData() == selected, "选中值一动没动"
        assert settings_close_flow.has_unsaved_changes(dialog) is False, (
            "回填让序号变了就当成用户改动 = 点 X 多问一句（本用例的判红点）")

        dialog.close()
        app.processEvents()
        assert seen == [], "没改过就不许提醒"
        assert writes == []
        assert closed == [True]
    finally:
        _drop(dialog)


def test_async_refill_then_a_real_pick_is_still_a_change(
        tmp_path, app, monkeypatch):
    """反向守卫：回填之后用户真的选了另一个档位 → **仍然**判脏（排除不许把真改动一起排掉）。"""
    dialog = _dialog(tmp_path, include_ai=True)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes = _writes_spy(monkeypatch, dialog)
    dialog.show()
    app.processEvents()
    try:
        select = dialog.balance_tier_mode_select
        _refill(select, extra_first=("回填占位", "__refill_placeholder__"))
        assert settings_close_flow.has_unsaved_changes(dialog) is False
        select.setCurrentData("__refill_placeholder__")
        assert settings_close_flow.has_unsaved_changes(dialog) is True, (
            "用户真的换了选中值，必须判脏（判断被排除过头了）")

        dialog.close()
        app.processEvents()
        assert len(seen) == 1, "真改动照样要提醒"
        assert writes == [], "X 不保存"
    finally:
        _drop(dialog)


def test_async_refill_rewriting_the_same_text_is_not_a_change(
        tmp_path, app, monkeypatch):
    """回填把同一份文本重新写回输入框/编辑框 → 不许提醒（同值回填这一支）。"""
    dialog = _dialog(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes = _writes_spy(monkeypatch, dialog)
    dialog.show()
    app.processEvents()
    try:
        spin_text = dialog.pet_opacity_spin.text()
        phrase = next(iter(dialog.dialogue_phrase_edits.values()))
        phrase_text = phrase.toPlainText()
        dialog.pet_opacity_spin.setValue(dialog.pet_opacity_spin.value())
        phrase.setPlainText(phrase_text)
        assert settings_close_flow.has_unsaved_changes(dialog) is False, (
            "同值回填不是改动（spin 文本与编辑框文本都还是原来那一份）")
        assert dialog.pet_opacity_spin.text() == spin_text

        dialog.close()
        app.processEvents()
        assert seen == []
        assert writes == []
    finally:
        _drop(dialog)


def test_unreadable_structure_state_asks_instead_of_breaking_the_close(
        tmp_path, app, monkeypatch):
    """结构状态读不出来 → 按「有改动」问一句，窗口**照旧关得掉**。

    这是 :func:`settings_close_flow._structural_state` 那条 ``except`` 的活口证明：
    异常若穿出 ``closeEvent``，点 X 就永远没有结果——正是本模块要消灭的那个病。
    """
    dialog = _dialog(tmp_path)
    seen: list = []
    _as_user_x(monkeypatch)
    _answer(monkeypatch, exit_anyway=True, seen=seen)
    writes = _writes_spy(monkeypatch, dialog)
    closed = _closed_watch(dialog)

    def boom(_editor):
        raise RuntimeError("模拟编辑器读不出来")

    monkeypatch.setattr(settings_close_flow, "_menu_layout_state", boom)
    dialog.show()
    app.processEvents()
    try:
        assert settings_close_flow.has_unsaved_changes(dialog) is True, (
            "答不出「改没改」就按有改动处理（多问一句，不静默丢）")
        dialog.close()
        app.processEvents()
        assert len(seen) == 1
        assert writes == []
        assert closed == [True], "读不出来也必须关得掉"
    finally:
        _drop(dialog)
