# -*- coding: utf-8 -*-
"""设置页按域拆分（4.5.0 C 线首刀）的接线回归。

口径：域装配搬进 ``pet/settings_domains/ai.py`` 之后，**骨架必须仍然在原来的位置
调用它、以原来的参数调用它**，且 no-chat 变体仍然整域消失。三条用例分别钉：

1. 骨架真的调了域模块（spy 计数 = 1），拿到的是同一个域页（``settingsDomain_ai``），
   组名与组序与搬移前一致；
2. ``include_ai=False``（no-chat 打包变体）时域模块返回 ``None``，侧栏没有
   「AI 与对话」，对话框里也没有 ``settingsDomain_ai``；
3. 该域的行仍走骨架的保存链（``_write_config``）：改一个本域开关 → 保存 → 配置键
   值正确。

只断言公开 seam 与既有契约（域页 / 组名 / 配置键），不断言私有调用顺序。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget

import pet.modern_settings_dialog as settings_mod
from pet.config import Config
from pet.settings_domains import ai as ai_domain

app = QApplication.instance() or QApplication([])

#: 搬移前就在的组名与组序（``page_content`` 里 sections 表的顺序即渲染顺序）。
_EXPECTED_SECTIONS = (
    "API 列表",
    "模型与连接",
    "场景扮演",
    "深度思考与联网",
    "系统通知",
    "助手回复朗读",
    "视觉能力",
    "生成参数（高级）",  # advanced 组：标题在 SettingsDisclosureHeader 上
    "对话窗口",
    "对话历史",
    "记忆",
    "工具（Agent）",
    "余额与服务状态",
)


def _spy(monkeypatch):
    calls = []
    original = ai_domain.build_ai_domain

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(ai_domain, "build_ai_domain", spy)
    return calls


def _section_titles(dialog) -> list[str]:
    from PySide6.QtWidgets import QLabel

    from pet.settings_widgets import SettingsSection

    domain = dialog.findChild(QWidget, "settingsDomain_ai")
    assert domain is not None, "AI 与对话域页缺失（settingsDomain_ai）"
    titles = []
    for section in domain.findChildren(SettingsSection):
        if section.toggle is not None:  # 高级组：标题在 disclosure 按钮上
            titles.append(section.toggle.text())
            continue
        label = next(
            (child for child in section.findChildren(QLabel)
             if child.objectName() == "sectionTitle"),
            None,
        )
        assert label is not None, "普通组必须有 #sectionTitle"
        titles.append(label.text())
    return titles


def test_skeleton_calls_the_ai_domain_module_and_keeps_the_domain_shape(tmp_path, monkeypatch):
    """骨架的唯一接线点：调用域模块一次，域页仍是同一个（组名/组序不变）。"""
    calls = _spy(monkeypatch)
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dialog = settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)

    assert len(calls) == 1, "域装配必须由 settings_domains.ai 完成且只做一次"
    assert calls[0][0] == (dialog,), "域模块的第一个参数就是宿主对话框"
    assert set(calls[0][1]) == {"claim", "claim_prefix", "page_content"}, (
        "认领/排布闭包必须由骨架传入（域模块不重建一份状态）"
    )
    assert tuple(_section_titles(dialog)) == _EXPECTED_SECTIONS
    dialog.close()
    app.processEvents()


def test_no_chat_variant_has_no_ai_domain(tmp_path, monkeypatch):
    """no-chat 变体（include_ai=False）：域模块返回 None，整域不出现。"""
    calls = _spy(monkeypatch)
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    dialog = settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=False)

    assert len(calls) == 1
    assert calls[0][0][0].ai_page is None
    assert dialog.findChild(QWidget, "settingsDomain_ai") is None
    sidebar = [dialog.sidebar.item(i).text() for i in range(dialog.sidebar.count())]
    assert "AI 与对话" not in sidebar
    dialog.close()
    app.processEvents()


def test_ai_domain_rows_still_round_trip_through_the_save_chain(tmp_path, monkeypatch):
    """该域的行仍由骨架的 ``_write_config`` 写回（零行为变化）。

    判据取**落盘后重新打开的配置**，不取宿主手里那个对象：``_write_config`` 的
    写回面是设置进程的路由配置（``settings_slot_config``），重开一次读盘才是
    用户下次启动看到的值。
    """
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    cfg = Config(base=tmp_path)
    dialog = settings_mod.ModernSettingsDialog(cfg, include_ai=True)
    before = Config(base=tmp_path).get("chat_auto_compact")
    dialog.ai_page.chat_auto_compact.setChecked(not before)

    assert dialog._write_config() is True
    assert Config(base=tmp_path).get("chat_auto_compact") == (not before)

    dialog.ai_page.chat_auto_compact.setChecked(before)
    assert dialog._write_config() is True
    assert Config(base=tmp_path).get("chat_auto_compact") == before
    dialog.close()
    app.processEvents()
