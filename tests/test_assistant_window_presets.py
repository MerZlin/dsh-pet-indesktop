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
        # 同一个键（不是新键），最大输出只读事实可展示、但绝不可手填（不禁止只读说明文字）
        assert model_caps.CONTEXT_WINDOW_KEY == "contextWindow"
        assert not hasattr(editor, "max_output_edit")
        assert not hasattr(editor, "max_output_combo")
        from PySide6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit
        editable_in_row = [
            w for cls in (QLineEdit, QAbstractSpinBox, QComboBox)
            for w in editor.max_output_row.findChildren(cls)
        ]
        assert editable_in_row == [], [type(w).__name__ for w in editable_in_row]
        assert editor.max_output_value_label.text()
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


def test_an_auto_known_window_still_offers_optional_manual_override():
    editor = _editor(known={"m-1": {"contextWindow": {"value": 200000, "source": "catalog"}}})
    try:
        assert editor.offers_window_override() is True
        assert editor.window_row.isHidden() is False
        assert "200k" in editor.auto_label.text()
        # 没动过 ⇒ apply 不改写目录来源
        applied = editor.apply([{"id": "m-1", "facts": {}}])[0]
        assert applied["facts"] == {}
    finally:
        editor.deleteLater()


def test_the_preset_copy_says_it_is_an_override_not_a_replacement():
    assert "覆盖" in settings_copy.MODEL_WINDOW_TITLE or "覆盖" in settings_copy.MODEL_FACTS_TITLE
    assert "最大输出" not in settings_copy.MODEL_WINDOW_HINT


def test_presets_and_custom_window_must_exceed_max_output():
    facts = {"maxOutputTokens": {"value": 393216, "source": "catalog"}}
    editor = _editor(facts=facts)
    try:
        combo = editor.window_combo
        model = combo.model()
        assert model.item(combo.findData(256_000)).isEnabled() is False
        assert model.item(combo.findData(500_000)).isEnabled() is True
        assert editor.window_note.isHidden() is False
        assert "最大输出" in editor.window_note.text()
        assert "256k" in editor.window_note.text()
        assert "393216" not in editor.window_note.text(), "屏上要用紧凑写法"
        editor.choose_window_preset(256_000)
        assert model_caps.CONTEXT_WINDOW_KEY not in editor.edits.get(("conn:one", "m-1"), {})
        assert editor.error_label.isVisible() is True
        assert "最大输出" in editor.error_label.text()
        editor.window_combo.setCurrentIndex(combo.findData("custom"))
        _pump()
        editor.window_edit.setText("200000")
        _pump()
        assert editor.error_label.isVisible() is True
        assert model_caps.CONTEXT_WINDOW_KEY not in editor.edits.get(("conn:one", "m-1"), {})
        editor.window_edit.setText("500000")
        _pump()
        assert editor.error_label.isVisible() is False
        assert editor.edits[("conn:one", "m-1")][model_caps.CONTEXT_WINDOW_KEY] == {
            "value": 500_000, "source": model_caps.SOURCE_USER}
    finally:
        editor.deleteLater()

    editor = _editor(known={"m-1": {"maxOutputTokens": {
        "value": 300_000, "source": "catalog"}}})
    try:
        combo = editor.window_combo
        model = combo.model()
        assert model.item(combo.findData(256_000)).isEnabled() is False
        assert model.item(combo.findData(500_000)).isEnabled() is True
    finally:
        editor.deleteLater()


@pytest.mark.parametrize("source", [model_caps.SOURCE_PROVIDER, model_caps.SOURCE_CATALOG])
def test_clearing_user_window_override_restores_known_auto_baseline(source):
    facts = {"contextWindow": {"value": 256_000, "source": model_caps.SOURCE_USER}}
    known = {"m-1": {"contextWindow": {"value": 131_072, "source": source}}}
    editor = _editor(facts=facts, known=known)
    try:
        assert editor.clear_window_override() is True
        applied = editor.apply([{"id": "m-1", "facts": facts}])[0]["facts"]
        assert applied["contextWindow"] == {"value": 131_072, "source": source}
        assert editor.window_edit.text() == "131072"
    finally:
        editor.deleteLater()


def test_editing_override_remembers_provider_baseline_for_clear():
    facts = {"contextWindow": {"value": 131_072, "source": model_caps.SOURCE_PROVIDER}}
    editor = _editor(facts=facts, known={})
    try:
        editor.choose_window_preset(1_000_000)
        applied = editor.apply([{"id": "m-1", "facts": facts}])[0]["facts"]
        assert applied["contextWindow"] == {
            "value": 1_000_000, "source": model_caps.SOURCE_USER}
        # 保存后重启编辑器：文档里只剩用户覆盖，内存里记着改前那份 provider 基线
        editor.reset([{"id": "m-1", "facts": applied}], "m-1",
                     connection="conn:one", known={})
        editor.clear_window_override()
        cleared = editor.apply([{"id": "m-1", "facts": applied}])[0]["facts"]
        assert cleared["contextWindow"] == {
            "value": 131_072, "source": model_caps.SOURCE_PROVIDER}
    finally:
        editor.deleteLater()


def test_clearing_the_window_input_restores_known_baseline():
    facts = {"contextWindow": {"value": 256_000, "source": model_caps.SOURCE_USER}}
    known = {"m-1": {"contextWindow": {
        "value": 131_072, "source": model_caps.SOURCE_PROVIDER}}}
    editor = _editor(facts=facts, known=known)
    try:
        editor.window_combo.setCurrentIndex(editor.window_combo.findData("custom"))
        _pump()
        editor.window_edit.clear()
        _pump()
        assert editor.window_edit.text() == "131072"
        applied = editor.apply([{"id": "m-1", "facts": facts}])[0]["facts"]
        assert applied["contextWindow"] == {
            "value": 131_072, "source": model_caps.SOURCE_PROVIDER}
    finally:
        editor.deleteLater()


def test_clearing_without_any_baseline_removes_the_window_fact():
    facts = {"contextWindow": {"value": 131_072, "source": model_caps.SOURCE_USER}}
    editor = _editor(facts=facts, known={})
    try:
        editor.clear_window_override()
        cleared = editor.apply([{"id": "m-1", "facts": facts}])[0]["facts"]
        assert "contextWindow" not in cleared
    finally:
        editor.deleteLater()
