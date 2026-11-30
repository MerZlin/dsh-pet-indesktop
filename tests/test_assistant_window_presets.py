# -*- coding: utf-8 -*-
"""上下文窗口的**手动覆盖预设**（用户最新要求）。

口径（`PRODUCT-EXPANSION-REQUEST-2026-11-22.md` 末段）：
默认自动识别不变；需要手动覆盖时给 **1M / 700k / 500k / 256k** 四档 + 自定义准确正整数；
自定义只在需要时出现；非法值说人话且**不写盘**；写的是同一个既有 context window 键（CAS），
主模型与鱼群角色同一条事实优先级；**绝不**再出现"最大输出"作业。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import model_caps, settings_copy  # noqa: E402
from pet.assistant.settings_sections import ModelFactsEditor  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(n: int = 4) -> None:
    for _ in range(n):
        app.processEvents()


def _editor(*, facts=None, known=None):
    editor = ModelFactsEditor(self_disclosure=False)
    editor.reset([{"id": "m-1", "facts": facts or {}}], "m-1",
                 connection="conn:one", known=known or {})
    editor.resize(520, 260)
    editor.show()
    _pump()
    return editor


def test_the_four_presets_are_offered_with_exact_values():
    from pet.assistant.settings_sections import WINDOW_PRESETS

    assert WINDOW_PRESETS == ((256_000, "256k"), (500_000, "500k"),
                              (700_000, "700k"), (1_000_000, "1M"))


def test_choosing_a_preset_writes_the_same_context_window_key():
    editor = _editor()
    try:
        assert editor.offers_window_override() is True
        editor.choose_window_preset(1_000_000)
        entry = editor.edits[("conn:one", "m-1")][model_caps.CONTEXT_WINDOW_KEY]
        assert entry["value"] == 1_000_000
        assert entry["source"] == model_caps.SOURCE_USER
        # 同一个键（不是新键）、且没有"最大输出"这一类作业
        assert model_caps.CONTEXT_WINDOW_KEY == "contextWindow"
        assert not hasattr(editor, "max_output_edit")
        assert "最大输出" not in "".join(lbl.text() for lbl in editor.findChildren(type(editor.hint)))
    finally:
        editor.deleteLater()


def test_an_existing_custom_value_selects_custom_and_fills_it():
    editor = _editor(facts={"contextWindow": {"value": 131072, "source": "user"}})
    try:
        assert editor.window_is_custom() is True
        assert editor.window_edit.text() == "131072"
        assert editor.window_combo.currentData() == "custom"
    finally:
        editor.deleteLater()


def test_custom_is_only_shown_when_selected():
    editor = _editor(facts={"contextWindow": {"value": 256000, "source": "user"}})
    try:
        # 命中预设：自定义那一格不出现
        assert editor.window_combo.currentData() == 256000
        assert editor.window_edit.isHidden() is True
        editor.window_combo.setCurrentIndex(editor.window_combo.findData("custom"))
        _pump()
        assert editor.window_edit.isHidden() is False
    finally:
        editor.deleteLater()


def test_an_invalid_custom_value_is_explained_and_never_written():
    editor = _editor()
    try:
        editor.window_combo.setCurrentIndex(editor.window_combo.findData("custom"))
        _pump()
        editor.window_edit.setText("12x")
        _pump()
        assert editor.error_label.isVisible() is True
        assert "正整数" in editor.error_label.text(), editor.error_label.text()
        assert model_caps.CONTEXT_WINDOW_KEY not in editor.edits.get(("conn:one", "m-1"), {})
        editor.window_edit.setText("0")
        _pump()
        assert editor.error_label.isVisible() is True, "0 不是合法窗口"
        assert model_caps.CONTEXT_WINDOW_KEY not in editor.edits.get(("conn:one", "m-1"), {})
    finally:
        editor.deleteLater()


def test_a_valid_custom_value_is_written_with_user_source():
    editor = _editor()
    try:
        editor.window_combo.setCurrentIndex(editor.window_combo.findData("custom"))
        _pump()
        editor.window_edit.setText("131072")
        _pump()
        assert editor.error_label.isVisible() is False
        entry = editor.edits[("conn:one", "m-1")][model_caps.CONTEXT_WINDOW_KEY]
        assert entry == {"value": 131072, "source": model_caps.SOURCE_USER}
    finally:
        editor.deleteLater()


def test_an_auto_known_window_does_not_ask_the_user_at_all():
    editor = _editor(known={"m-1": {"contextWindow": {"value": 200000, "source": "catalog"}}})
    try:
        assert editor.offers_window_override() is False
        assert editor.window_row.isHidden() is True, "自动识别已经有窗口就不摆手动覆盖"
    finally:
        editor.deleteLater()


def test_the_preset_copy_says_it_is_an_override_not_a_replacement():
    assert "覆盖" in settings_copy.MODEL_WINDOW_TITLE or "覆盖" in settings_copy.MODEL_FACTS_TITLE
    assert "最大输出" not in settings_copy.MODEL_WINDOW_HINT
