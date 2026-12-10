"""设置侧栏「使用手册」：常见问题 / 使用说明 / 给 AI 的提示词。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QPlainTextEdit,
    QWidget,
)

from ... import paths
from .base import SettingsPage, make_button, register_search_terms
from .manual_content import AI_PROMPT_TEMPLATE, FAQ_SECTIONS, WIKI_SECTIONS
from .mod_ai_prompts import (
    MOD_AI_PROMPT_KEYWORDS,
    MOD_PROMPT_TEMPLATES,
    get_mod_prompt_template,
    render_mod_prompt,
)


class ManualPage(SettingsPage):
    title = "使用手册"
    content_max_width = 900

    def __init__(self, host, parent=None) -> None:
        super().__init__(host, parent)
        self._build_faq()
        self._build_wiki()
        self._build_ai()

    # ------------------------------------------------------------ 子页
    def _build_faq(self) -> None:
        with self.tab("faq", "常见问题"):
            self.add_note(
                "按现象查：API 报错、没有声音、动画不动、CPU 高、全屏不隐藏、"
                "角色包/WebP 导入失败。"
            )
            for title, body in FAQ_SECTIONS:
                card = self.section(title)
                label = QLabel(body, self)
                label.setObjectName("settingHint")
                label.setWordWrap(True)
                card.add_widget(label)

    def _build_wiki(self) -> None:
        with self.tab("wiki", "使用说明"):
            self.add_note("第一次用可以先看「第一次启动」「右键菜单」「AI 对话」三节。")
            for title, body in WIKI_SECTIONS:
                card = self.section(title)
                label = QLabel(body, self)
                label.setObjectName("settingHint")
                label.setWordWrap(True)
                card.add_widget(label)

    def _build_ai(self) -> None:
        with self.tab("ai", "给 AI 的提示词"):
            self.add_note(
                "把下面的提示词直接复制给任意 AI（如 DeepSeek、ChatGPT、Claude、Cursor 等），"
                "既可以让 AI 带你从零做自己的桌宠 Mod，也可以让它帮你读写桌宠设置。"
                "提示词里的路径均由程序按当前安装位置自动填写。"
            )
            self._build_mod_prompt_card()
            self._build_settings_prompt_card()

    def _build_mod_prompt_card(self) -> None:
        card = self.section("让 AI 帮你做 Mod（小白前置提示词）")
        self.mod_type_combo = QComboBox(self)
        self.mod_type_combo.setObjectName("manualModTypeCombo")
        self.mod_type_combo.setAccessibleName("Mod 类型")
        self.mod_type_combo.setAccessibleDescription(
            "选择你想制作的桌宠 Mod 类型，下方前置提示词会自动切换为对应的接口规范与安装指南。"
        )
        self.mod_type_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.mod_type_combo.setMinimumContentsLength(12)
        for tpl in MOD_PROMPT_TEMPLATES:
            self.mod_type_combo.addItem(tpl.label, tpl.key)
        self.mod_type_combo.currentIndexChanged.connect(self._on_mod_type_changed)
        card.add_row(
            "Mod 类型",
            self.mod_type_combo,
            "按你想做的类型选一项；不确定选哪种时保持第一项，AI 会先帮你选方案。",
            search_keys=("做 Mod", "自制 Mod", "Mod 类型", "前置提示词", "小白"),
            expand=True,
        )

        self.mod_type_hint = QLabel("", self)
        self.mod_type_hint.setObjectName("settingHint")
        self.mod_type_hint.setWordWrap(True)
        card.add_widget(self.mod_type_hint)

        self.mod_requirement_edit = QPlainTextEdit(self)
        self.mod_requirement_edit.setObjectName("manualModRequirement")
        self.mod_requirement_edit.setAccessibleName("描述你的 Mod 功能需求")
        self.mod_requirement_edit.setAccessibleDescription(
            "选填：用大白话写下你想做的桌宠功能，会自动拼入下方前置提示词；留空也可以直接复制。"
        )
        self.mod_requirement_edit.setMinimumHeight(64)
        self.mod_requirement_edit.setMaximumHeight(96)
        self.mod_requirement_edit.textChanged.connect(self._refresh_mod_prompt)
        card.add_row(
            "你的想法（选填）",
            self.mod_requirement_edit,
            "用大白话描述想做的效果，会实时拼进下方提示词；不填也能直接复制后发给 AI。",
            search_keys=("功能需求", "描述需求", "自己做 Mod"),
            expand=True,
        )

        self.mod_prompt_edit = QPlainTextEdit(self)
        self.mod_prompt_edit.setReadOnly(True)
        self.mod_prompt_edit.setMinimumHeight(190)
        self.mod_prompt_edit.setObjectName("manualModAiPrompt")
        self.mod_prompt_edit.setAccessibleName("可复制的 Mod 开发前置提示词")
        self.mod_prompt_edit.setAccessibleDescription(
            "包含当前电脑真实路径、petcore 0.5.0 Mod 接口约束与你的需求说明，可直接复制给 AI。"
        )
        register_search_terms(self.mod_prompt_edit, *MOD_AI_PROMPT_KEYWORDS)
        card.add_widget(self.mod_prompt_edit)

        row = QWidget(self)
        self.copy_mod_prompt_button = make_button("复制 Mod 提示词", row, primary=True)
        self.copy_mod_prompt_button.setObjectName("copyModPromptButton")
        self.copy_mod_prompt_button.setAccessibleDescription(
            "将当前选中的 Mod 前置提示词和你的需求描述复制到剪贴板，直接发给 AI 即可开始制作。"
        )
        self.copy_mod_prompt_button.clicked.connect(self._copy_mod_prompt)
        self.export_mod_prompt_button = make_button("导出提示词 (.md)", row)
        self.export_mod_prompt_button.setObjectName("exportModPromptButton")
        self.export_mod_prompt_button.clicked.connect(self._export_mod_prompt)
        self.open_mods_page_button = make_button("前往扩展管理", row)
        self.open_mods_page_button.setObjectName("openModsFromManualButton")
        self.open_mods_page_button.clicked.connect(self._open_mods_page)
        card.add_buttons(
            [
                self.copy_mod_prompt_button,
                self.export_mod_prompt_button,
                self.open_mods_page_button,
            ]
        )

        self.mod_prompt_status = QLabel("", self)
        self.mod_prompt_status.setObjectName("settingHint")
        self.mod_prompt_status.setWordWrap(True)
        card.add_widget(self.mod_prompt_status)

        self._on_mod_type_changed()

    def _build_settings_prompt_card(self) -> None:
        card = self.section("让 AI 帮你自定义桌宠（设置 / 素材分组 / 右键菜单）")
        hint = QLabel(
            "把下面这段复制给 AI，它会先查公开控制面清单与 schema，再按你的要求用命令行安全改设置、整理动画菜单分组或编排右键菜单。",
            self,
        )
        hint.setObjectName("settingHint")
        hint.setWordWrap(True)
        card.add_widget(hint)
        self.prompt_edit = QPlainTextEdit(self)
        self.prompt_edit.setReadOnly(True)
        self.prompt_edit.setMinimumHeight(280)
        self.prompt_edit.setObjectName("manualAiPrompt")
        self.prompt_edit.setAccessibleName("自定义桌宠助手提示词")
        self.prompt_edit.setPlainText(self._prompt_text())
        card.add_widget(self.prompt_edit)

        row = QWidget(self)
        self.copy_button = make_button("复制提示词", row)
        self.copy_button.clicked.connect(self._copy_prompt)
        self.export_button = make_button("导出接口与设置说明", row)
        self.export_button.clicked.connect(self._export_guide)
        card.add_buttons([self.copy_button, self.export_button])
        self.status = QLabel("", self)
        self.status.setObjectName("settingHint")
        self.status.setWordWrap(True)
        card.add_widget(self.status)

    # ------------------------------------------------------------ 路径
    @property
    def data_root(self) -> Path:
        return Path(str(getattr(self.host, "root", Path.cwd())))

    def _program_dir(self) -> str:
        if getattr(sys, "frozen", False):
            return str(Path(sys.executable).resolve().parent)
        try:
            return str(paths.repo_root())
        except Exception:  # noqa: BLE001
            return str(Path.cwd())

    def _prompt_text(self) -> str:
        root = self.data_root
        return AI_PROMPT_TEMPLATE.format(
            program_dir=self._program_dir(),
            data_root=str(root),
            config_path=str(root / "config.json"),
            pet_config_path=str(root / "config-pet-N.json"),
            schema_path=str(root / "settings-schema.json"),
            ai_surface_path=str(root / "ai-surface.json"),
            anim_groups_path=str(root / "animation-groups.json"),
        )

    def _current_mod_type(self) -> str:
        data = self.mod_type_combo.currentData()
        return str(data) if data else MOD_PROMPT_TEMPLATES[0].key

    def _mod_prompt_text(self) -> str:
        return render_mod_prompt(
            self._current_mod_type(),
            data_root=self.data_root,
            user_requirement=self.mod_requirement_edit.toPlainText(),
            program_dir=self._program_dir(),
        )

    def _on_mod_type_changed(self, *_args) -> None:
        tpl = get_mod_prompt_template(self._current_mod_type())
        self.mod_type_hint.setText(tpl.summary)
        self.mod_requirement_edit.setPlaceholderText(tpl.placeholder)
        self._refresh_mod_prompt()

    def _refresh_mod_prompt(self, *_args) -> None:
        self.mod_prompt_edit.setPlainText(self._mod_prompt_text())

    # ------------------------------------------------------------ 动作
    def _copy_mod_prompt(self) -> None:
        text = self.mod_prompt_edit.toPlainText()
        QApplication.clipboard().setText(text)
        tpl = get_mod_prompt_template(self._current_mod_type())
        self.mod_prompt_status.setText(
            f"已复制「{tpl.label}」提示词（{len(text)} 字符），直接粘贴给你的 AI 即可开始制作。"
        )

    def _export_mod_prompt(self) -> None:
        root = self.data_root
        root.mkdir(parents=True, exist_ok=True)
        tpl = get_mod_prompt_template(self._current_mod_type())
        out_path = root / f"mod-ai-prompt-{tpl.key}.md"
        try:
            out_path.write_text(
                f"# DSH 桌宠 Mod 开发前置提示词（{tpl.label}）\n\n"
                + self.mod_prompt_edit.toPlainText().rstrip()
                + "\n",
                encoding="utf-8",
            )
        except OSError:
            self.mod_prompt_status.setText("导出失败：数据目录不可写。")
            return
        self.mod_prompt_status.setText(
            f"已导出：{out_path}（可直接拖给支持上传文档的 AI）。"
        )

    def _open_mods_page(self) -> None:
        parent = self.parentWidget()
        while parent is not None:
            select_page = getattr(parent, "select_page", None)
            if callable(select_page):
                select_page("mods")
                return
            parent = parent.parentWidget()
        nav = getattr(self.host, "navigate_settings", None)
        if callable(nav):
            nav("mods")

    def _copy_prompt(self) -> None:
        text = self.prompt_edit.toPlainText()
        QApplication.clipboard().setText(text)
        self.status.setText(f"已复制 {len(text)} 个字符到剪贴板。")

    def _export_guide(self) -> None:
        root = self.data_root
        root.mkdir(parents=True, exist_ok=True)
        schema_path = root / "settings-schema.json"
        surface_path = root / "ai-surface.json"
        guide_path = root / "settings-guide.md"
        try:
            from ...ctl.surface import build_surface_payload
            from ...settings_schema import as_dicts

            schema = {
                "schema": 1,
                "count": len(as_dicts()),
                "settings": as_dicts(),
            }
            schema_path.write_text(
                json.dumps(schema, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            surface_path.write_text(
                json.dumps(build_surface_payload(root), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            guide_path.write_text(
                "# DSH 桌宠自定义与 AI 接口说明\n\n"
                + self.prompt_edit.toPlainText()
                + "\n\n## 设置 schema\n\n见 `settings-schema.json`。\n"
                + "\n## 控制面能力清单\n\n见 `ai-surface.json`。\n",
                encoding="utf-8",
            )
        except OSError:
            self.status.setText("导出失败：数据目录不可写。")
            return
        self.status.setText(f"已导出：{schema_path}、{surface_path} 与 {guide_path}")

    def keywords(self) -> list[str]:
        return [
            "使用手册",
            "使用说明",
            "常见问题",
            "FAQ",
            "API",
            "401",
            "429",
            "WebP",
            "精灵表",
            "AI",
            "提示词",
            "wiki",
            "manual",
            "教程",
            *MOD_AI_PROMPT_KEYWORDS,
        ]
