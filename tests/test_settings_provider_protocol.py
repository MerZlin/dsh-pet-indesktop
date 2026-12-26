# -*- coding: utf-8 -*-
"""N05 设置面：协议（Harness 的 `--provider`）在设置页上真的改得动。

数据层与 CLI 接线已在 `tests/test_harness_provider_protocol.py` 钉住（`ProviderConfig`
读回、非法值按 openai、argv 里的 `--provider`）。这里只回答"用户够不够得着它"：

1. **够得着**：设置页「模型与连接」组里有这一行，四档与显示名同源于
   `models.HARNESS_PROTOCOLS` / `HARNESS_PROTOCOL_LABELS`（页面不另写字面量）；
2. **存得对**：选了非默认协议 → 落盘的就是它；改回 `openai` → 配置文件里**不多出**
   这个键（没选过协议的用户文件形状一位不变）；
3. **搜得到**：设置搜索输入「协议」命中这一行，且它落在「模型与连接」组里，不掉进
   「待分类（开发期）」（`pet/settings_domains/ai.py` 的认领）；
4. **放弃就真的没有**：只动下拉、不保存 → 磁盘上没有这个键，重新打开读到的是打开时
   那一份。保存/取消语义跟随这一页既有的（本页只在 `save()` 里写配置，宿主设置窗的
   Esc 也是走那条保存闸门），本批**不新造**第二种语义。
5. **旧对话框不增控件、也不许抹掉它**：`ChatSettingsDialog`（托盘「AI 设置」那条即存
   入口）与 `context_window` / `max_output_tokens` 同一口径——没有控件，但保存一次
   之后值仍在，"添加（复制）"要把协议一起带过去。
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtWidgets import QApplication

from pet.chat.models import HARNESS_PROTOCOL_LABELS, HARNESS_PROTOCOLS
from pet.settings_widgets import SettingRow, SettingsSection

app = QApplication.instance() or QApplication([])

ROW_KEY = "settingRow_provider_protocol"


def _page(config):
    from pet.chat.ai_settings_page import _AiSettingsPage

    return _AiSettingsPage(config)


def _stored_providers(config):
    """写进 config.json 的那一份 chat.providers（读盘，不看内存）。"""
    return json.loads(config.path.read_text(encoding="utf-8"))["chat"]["providers"]


def _section_of(widget) -> SettingsSection:
    parent = widget.parentWidget()
    while parent is not None and not isinstance(parent, SettingsSection):
        parent = parent.parentWidget()
    assert parent is not None, "行必须落在某个 SettingsSection 内"
    return parent


def _section_title(section: SettingsSection) -> str:
    from PySide6.QtWidgets import QLabel

    if section.toggle is not None:  # 高级组：标题在 disclosure 按钮上
        return section.toggle.text()
    label = next((child for child in section.findChildren(QLabel)
                  if child.objectName() == "sectionTitle"), None)
    assert label is not None, "普通组必须有 #sectionTitle"
    return label.text()


# --------------------------------------------------------------- ① 够得着
def test_the_settings_page_offers_all_four_protocols_with_their_display_names(tmp_path):
    """四档、顺序、显示名都来自 models 那一份；行在「模型与连接」组里。"""
    from pet.config import Config

    page = _page(Config(base=tmp_path))
    try:
        control = page.protocol
        assert control.count() == len(HARNESS_PROTOCOLS) == 4
        assert [control.itemData(i) for i in range(4)] == list(HARNESS_PROTOCOLS), (
            "下拉的取值就是 Harness 认的四个协议，顺序同 HARNESS_PROTOCOLS")
        labels = [control.itemText(i) for i in range(4)]
        assert labels == [HARNESS_PROTOCOL_LABELS[p] for p in HARNESS_PROTOCOLS]
        assert len(set(labels)) == 4, "四个协议不能有两个同名的选项"
        assert control.currentData() == "openai", "默认仍是 openai（旧配置行为不变）"
        # 自绘文本区不带省略号：控件装不下最长那条文案就是把末字裁掉，用户看到的
        # 显示名会是半截（实测 230px 只够「OpenAI Chat Completi…」）。
        assert control.width() >= control.suggestedWidth(), (
            f"宽度 {control.width()} 放不下最长项 {control.suggestedWidth()}")

        row = page.findChild(SettingRow, ROW_KEY)
        assert row is not None, "设置页缺少协议这一行"
        assert _section_title(_section_of(row)) == "模型与连接"
        # 一致性提示是**只读**的：讲清"协议 vs 路径"两件事，且不拦保存。
        hint = row.hint_label.text()
        assert "助手" in hint, hint
        assert "路径" in hint, hint
        assert "不一致" in hint, hint
        assert page.isEnabled(), "这一行不许把保存能力关掉"
    finally:
        page.close()
        app.processEvents()


# --------------------------------------------------------------- ② 存得对
def test_what_the_page_saves_is_what_the_harness_is_launched_with(tmp_path, monkeypatch):
    """端到端：设置页保存的协议 = 真 `Config` 读回 = Harness argv 里的 `--provider`。

    两段各有一条守卫（本文件的落盘、`test_harness_provider_protocol.py` 的 argv），
    这里把接缝接起来跑一遍：中间隔着的一次落盘与一次读回都是真的。
    """
    from pet.assistant import harness_session as session_mod
    from pet.chat import models as chat_models
    from pet.config import Config

    class _SentinelKeyring:
        def get(self, ref):
            return "sentinel-provider-key" if ref == "provider/openai-main" else ""

    monkeypatch.setattr(chat_models, "SecretStore", _SentinelKeyring)
    config = Config(base=tmp_path)
    settings = config.chat_settings()
    settings.active_config.api_key_ref = "provider/openai-main"
    settings.active_config.api_key = ""
    config.set_chat_settings(settings)
    config.save()
    page = _page(config)
    try:
        page.protocol.setCurrentData("anthropic")
        page.save()
        assert config.save()
    finally:
        page.close()
        app.processEvents()

    reopened = Config(base=tmp_path)  # 另一个进程视角：只认盘上那一份
    argv, env, refusal = session_mod.provider_cli_detail(reopened)
    assert refusal == "", refusal
    index = list(argv).index("--provider")
    assert argv[index + 1] == "anthropic", argv
    assert session_mod.PROVIDER_KEY_ENV in env
    assert env[session_mod.PROVIDER_KEY_ENV] == "sentinel-provider-key"


def test_a_non_default_protocol_is_saved_and_openai_never_reaches_the_file(tmp_path):
    """选 anthropic → 落盘就是它；改回 openai → 那个键从文件里消失。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    page = _page(config)
    try:
        page.protocol.setCurrentData("anthropic")
        page.save()
        assert config.save()
    finally:
        page.close()
        app.processEvents()

    stored = _stored_providers(config)["openai-main"]
    assert stored.get("protocol") == "anthropic", stored

    reopened = _page(config)
    try:
        assert reopened.protocol.currentData() == "anthropic", "重新打开要读到存下去的那个"
        reopened.protocol.setCurrentData("openai")
        reopened.save()
        assert config.save()
    finally:
        reopened.close()
        app.processEvents()

    assert "protocol" not in _stored_providers(config)["openai-main"], (
        "没选过协议的用户，配置文件不许因此多出一个键")


def test_a_switched_provider_keeps_its_own_protocol(tmp_path):
    """协议是**每个服务商**的：复制出的一份跟随复制源，切回去不串。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    page = _page(config)
    try:
        page.protocol.setCurrentData("gemini")
        page._add_provider()
        copied = page.settings.active_provider
        assert copied != "openai-main"
        assert page.protocol.currentData() == "gemini", "「添加」= 复制当前服务商，协议跟着走"
        page.provider_combo.setCurrentData("openai-main")
        assert page.protocol.currentData() == "gemini", "切回去读的是自己的草稿"
        page.save()
        assert config.save()
    finally:
        page.close()
        app.processEvents()

    stored = _stored_providers(config)
    assert stored["openai-main"].get("protocol") == "gemini"
    assert stored[copied].get("protocol") == "gemini"


# --------------------------------------------------------------- ③ 搜得到
def test_settings_search_finds_the_protocol_row(tmp_path, monkeypatch):
    """真实搜索框输入「协议」→ 命中这一行，且它在「模型与连接」组里。"""
    import pet.modern_settings_dialog as settings_mod
    from pet.config import Config

    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dialog = settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)
    try:
        dialog.search_edit.setText("")
        app.processEvents()
        dialog.search_edit.setText("协议")
        app.processEvents()

        matches = list(dialog._search_matches)
        keys = [row.objectName() for row in matches]
        assert ROW_KEY in keys, f"搜索「协议」搜不到这一行：{keys}"
        assert dialog.search_status.text().startswith(
            f"{keys.index(ROW_KEY) + 1}/{len(keys)} · 协议"), dialog.search_status.text()

        row = dialog.findChild(SettingRow, ROW_KEY)
        assert _section_title(_section_of(row)) == "模型与连接", (
            "没在 settings_domains/ai.py 里认领就会掉进「待分类（开发期）」")
    finally:
        dialog.close()
        app.processEvents()


# --------------------------------------------------------------- ④ 放弃就真的没有
def test_an_unsaved_protocol_choice_never_reaches_the_file(tmp_path):
    """只动下拉、没有任何保存动作 → 磁盘上没有这个键；重新打开是打开时那一份。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    page = _page(config)
    try:
        page.protocol.setCurrentData("responses")
        assert config.save(), "落盘的是**没有动过**的那份配置"
    finally:
        page.close()
        app.processEvents()

    assert "protocol" not in _stored_providers(config)["openai-main"], (
        "未保存的草稿不许进配置文件")

    reopened = _page(config)
    try:
        assert reopened.protocol.currentData() == "openai", "重新打开回到打开时那份快照"
    finally:
        reopened.close()
        app.processEvents()


# --------------------------------------------------------------- ⑤ 旧对话框
def test_the_legacy_dialog_has_no_protocol_control_and_never_resets_it(tmp_path):
    """旧对话框不增控件；它保存一次之后协议仍在（与 context_window 同一口径）。"""
    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    config = Config(base=tmp_path)
    settings = config.chat_settings()
    settings.providers["openai-main"].protocol = "anthropic"
    config.set_chat_settings(settings)
    assert config.save()

    dialog = ChatSettingsDialog(config)
    try:
        assert dialog.findChild(SettingRow, ROW_KEY) is None
        assert not hasattr(dialog, "protocol")
        dialog.save()
    finally:
        dialog.close()
        app.processEvents()

    assert _stored_providers(config)["openai-main"].get("protocol") == "anthropic", (
        "旧入口保存一次就把协议抹成默认值 = 用户手改的配置被静默回滚")


def test_the_legacy_dialog_copies_the_protocol_onto_a_duplicated_provider(tmp_path):
    """「添加」= 复制当前服务商：复制品说的是同一套协议，不是静默变成 openai。"""
    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    config = Config(base=tmp_path)
    settings = config.chat_settings()
    settings.providers["openai-main"].protocol = "anthropic"
    config.set_chat_settings(settings)
    assert config.save()

    dialog = ChatSettingsDialog(config)
    try:
        dialog._add_provider()
        copy_id = dialog.settings.active_provider
        dialog.save()
    finally:
        dialog.close()
        app.processEvents()

    assert _stored_providers(config)[copy_id].get("protocol") == "anthropic"


@pytest.mark.parametrize("protocol", HARNESS_PROTOCOLS)
def test_every_protocol_has_its_own_label(protocol):
    """显示名表与协议表同集：多一个少一个都是设置页上的空选项。"""
    assert set(HARNESS_PROTOCOL_LABELS) == set(HARNESS_PROTOCOLS)
