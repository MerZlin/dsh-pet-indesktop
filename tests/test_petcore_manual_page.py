# -*- coding: utf-8 -*-
"""使用手册页：3 个子页、可复制提示词、导出 schema/guide。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from petcore.config import Config
from petcore.ui.settings.base import page_search_texts
from petcore.ui.settings.mod_ai_prompts import (
    MOD_PROMPT_TEMPLATES,
    render_mod_prompt,
)
from petcore.ui.settings.page_manual import ManualPage


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _page(tmp_path: Path) -> ManualPage:
    host = SimpleNamespace(config=Config(tmp_path), root=tmp_path)
    return ManualPage(host)


def test_manual_page_has_three_tabs(app, tmp_path: Path) -> None:
    page = _page(tmp_path)
    try:
        tabs = page._tab_container
        assert tabs._keys == ["faq", "wiki", "ai"]
        assert tabs._labels == ["常见问题", "使用说明", "给 AI 的提示词"]
        assert page.dirty() is False
        assert "使用手册" in page.title
        assert "WebP" in page.keywords()
    finally:
        page.deleteLater()


def test_manual_page_faq_covers_api_errors(app, tmp_path: Path) -> None:
    page = _page(tmp_path)
    try:
        texts = [label.text() for label in page.findChildren(QLabel)]
        assert any("API 返回 401" in text for text in texts)
        assert any("429" in text for text in texts)
        assert any("WebP" in text for text in texts)
    finally:
        page.deleteLater()


def test_manual_page_is_searchable_by_row_text(app, tmp_path: Path) -> None:
    page = _page(tmp_path)
    try:
        texts = page_search_texts(page)
        assert any("API 返回 401" in text for text in texts)
        assert any("WebP" in text for text in texts)
    finally:
        page.deleteLater()


def test_manual_prompt_contains_real_paths_and_can_be_copied(
    app, tmp_path: Path
) -> None:
    page = _page(tmp_path)
    try:
        prompt = page.prompt_edit.toPlainText()
        assert str(tmp_path) in prompt
        assert "petcore settings list" in prompt
        assert "settings-schema.json" in prompt
        page._copy_prompt()
        assert "petcore settings list" in QApplication.clipboard().text()
    finally:
        page.deleteLater()


def test_manual_page_exports_schema_and_guide(app, tmp_path: Path) -> None:
    page = _page(tmp_path)
    try:
        page._export_guide()
        schema = json.loads((tmp_path / "settings-schema.json").read_text(encoding="utf-8"))
        assert schema["schema"] == 1
        assert schema["count"] > 200
        surface = json.loads((tmp_path / "ai-surface.json").read_text(encoding="utf-8"))
        assert surface["ok"] is True
        assert surface["schema"] == 1
        domain_names = {item["domain"] for item in surface["domains"]}
        assert {
            "ai",
            "settings",
            "catalog",
            "anim-groups",
            "menu",
            "persona",
            "todo",
            "memory",
            "meme",
            "api-service",
            "pets",
        } <= domain_names
        assert (tmp_path / "settings-guide.md").is_file()
        guide_text = (tmp_path / "settings-guide.md").read_text(encoding="utf-8")
        assert "设置 schema" in guide_text
        assert "ai-surface.json" in guide_text
    finally:
        page.deleteLater()


def test_mod_prompt_templates_render_for_every_type_and_handle_braces(tmp_path: Path) -> None:
    keys = [tpl.key for tpl in MOD_PROMPT_TEMPLATES]
    assert keys == ["auto", "interactive", "chat_view", "window_game", "ai_voice_screen", "character"]

    for tpl in MOD_PROMPT_TEMPLATES:
        rendered_empty = render_mod_prompt(
            tpl.key,
            data_root=tmp_path,
            program_dir=tmp_path / "app",
            frozen=False,
        )
        assert str(tmp_path) in rendered_empty
        assert str(tmp_path / "mods") in rendered_empty
        assert "python -m petcore" in rendered_empty
        assert "请在这里用大白话描述你想做的 Mod 功能" in rendered_empty
        for token in ("{program_dir}", "{data_root}", "{mods_dir}", "{log_path}", "{cli_cmd}", "{user_requirement}"):
            assert token not in rendered_empty

        # 用户输入含花括号/JSON 片段绝不能触发格式化异常
        custom_need = '我想做一个 {"mode": "pomodoro"} 番茄钟，支持 {minutes} 分钟倒计时'
        rendered_custom = render_mod_prompt(
            tpl.key,
            data_root=tmp_path,
            user_requirement=custom_need,
            program_dir=tmp_path / "app",
            frozen=True,
        )
        assert custom_need in rendered_custom
        assert "dsh-pet-core" in rendered_custom

    assert "view_factories" in render_mod_prompt("chat_view", data_root=tmp_path)
    assert "set_dark" in render_mod_prompt("chat_view", data_root=tmp_path)
    assert "QDialog" in render_mod_prompt("window_game", data_root=tmp_path)
    assert "ports.credentials" in render_mod_prompt("ai_voice_screen", data_root=tmp_path)
    assert "screen_ask" in render_mod_prompt("ai_voice_screen", data_root=tmp_path)
    char_prompt = render_mod_prompt("character", data_root=tmp_path)
    assert '"kind": "content"' in char_prompt
    assert "body_box" in char_prompt
    assert "alpha >= 128" in char_prompt


def test_manual_page_mod_prompt_builder_switches_types_copies_and_exports(
    app, tmp_path: Path
) -> None:
    page = _page(tmp_path)
    try:
        assert page.mod_type_combo.count() == len(MOD_PROMPT_TEMPLATES)
        assert page.dirty() is False

        # 切换到独立小游戏类型并输入小白功能需求
        game_idx = page.mod_type_combo.findData("window_game")
        assert game_idx >= 0
        page.mod_type_combo.setCurrentIndex(game_idx)
        assert "小游戏" in page.mod_type_hint.text()
        assert "电子木鱼" in page.mod_requirement_edit.placeholderText()

        need = "帮我做一个 2048 桌面小游戏，点桌宠右键就能玩，自动存最高分"
        page.mod_requirement_edit.setPlainText(need)
        prompt_text = page.mod_prompt_edit.toPlainText()
        assert need in prompt_text
        assert "QDialog" in prompt_text
        assert str(tmp_path / "mods") in prompt_text
        assert page.dirty() is False

        page._copy_mod_prompt()
        assert QApplication.clipboard().text() == prompt_text
        assert "已复制" in page.mod_prompt_status.text()

        page._export_mod_prompt()
        exported = tmp_path / "mod-ai-prompt-window_game.md"
        assert exported.is_file()
        exported_text = exported.read_text(encoding="utf-8")
        assert need in exported_text
        assert "独立弹窗工具" in exported_text

        # 切换到角色素材包类型，确认正文立刻切为 content 包口径
        char_idx = page.mod_type_combo.findData("character")
        page.mod_type_combo.setCurrentIndex(char_idx)
        char_text = page.mod_prompt_edit.toPlainText()
        assert '"kind": "content"' in char_text
        assert need in char_text
        assert page.dirty() is False
    finally:
        page.deleteLater()


def test_manual_mod_prompt_deeplink_and_narrow_width(app, tmp_path: Path) -> None:
    from petcore.ui.settings.dialog import SettingsDialog
    from tests.test_petcore_settings import _host

    dlg = SettingsDialog(_host(tmp_path))
    try:
        dlg.resize(720, 500)
        dlg.show()
        app.processEvents()

        # 从扩展管理点击「获取 AI 制作提示词」直达使用手册 -> 给 AI 的提示词
        assert dlg.select_page("mods") is True
        app.processEvents()
        ext_page = dlg.page_for_key("mods")
        mods_sub = ext_page._entries["mods"][1]
        mods_sub.open_mod_prompts_button.click()
        app.processEvents()

        manual = dlg.page_for_key("manual")
        assert dlg.stack.currentWidget() is manual
        assert manual._tab_container.stack.currentIndex() == 2
        assert manual.scroll.horizontalScrollBar().maximum() == 0

        # 从「给 AI 的提示词」点击「前往扩展管理」可跳回扩展管理页
        manual.open_mods_page_button.click()
        app.processEvents()
        assert dlg.stack.currentWidget() is ext_page
    finally:
        dlg.close()
        dlg.deleteLater()
        app.processEvents()
