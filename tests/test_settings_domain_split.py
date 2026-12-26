# -*- coding: utf-8 -*-
"""设置页按域拆分（4.5.0 C 线首刀 / 第二刀）的接线回归。

口径：域装配搬进 ``pet/settings_domains/<域>.py`` 之后，**骨架必须仍然在原来的
位置调用它、以原来的参数调用它**，块内行为（组名 / 组序 / 标签 / 配置键）不变。
三条用例（每域各一组）分别钉：

1. 骨架真的调了域模块（spy 计数 = 1），参数据实传了认领/排布闭包，域页形状与
   搬移前一致；
2. ``include_ai=False``（no-chat 打包变体）时 AI 域返回 ``None``，侧栏没有
   「AI 与对话」，对话框里也没有 ``settingsDomain_ai``；
3. 该域的行仍走骨架的保存链（``_write_config``）：改本域控件 → 保存 → 配置键
   值正确（写盘 CAS 与写回面一字未动）。

第二刀（2026-11-27，桌宠 / 菜单两域）另加两条：域模块**不许**碰骨架状态（侧栏 /
页面栈 / 搜索索引 / 写盘），以及「域模块只有认领与排布」这条接线契约的 AST 形态。

只断言公开 seam 与既有契约（域页 / 组名 / 标签 / 配置键），不断言私有调用顺序。
"""
from __future__ import annotations

import ast
import os
import pathlib

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QWidget

import pet.modern_settings_dialog as settings_mod
from pet import feature_activation as _fa
from pet import pet_profiles
from pet.config import Config
from pet.music import settings as settings_music
from pet.settings_domains import ai as ai_domain
from pet.settings_domains import deskpet as deskpet_domain
from pet.settings_domains import menu as menu_domain
from pet.settings_widgets import SettingsSection, SettingsTabContainer

app = QApplication.instance() or QApplication([])

#: 搬移前就在的组名与组序（``page_content`` 里 sections 表的顺序即渲染顺序）。
#: 批 10C W4（2026-10-29）按产品决策撤掉「记忆」整组可见入口，故此处不再包含。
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
    "余额与服务状态",
)


def _spy(monkeypatch, module, name: str):
    """把某个域模块的构建器包一层，记下调用参数（域模块不许重建骨架状态）。"""
    calls = []
    original = getattr(module, name)

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, spy)
    return calls


def _spy_ai(monkeypatch):
    return _spy(monkeypatch, ai_domain, "build_ai_domain")


def _section_titles(dialog) -> list[str]:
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
    calls = _spy_ai(monkeypatch)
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
    calls = _spy_ai(monkeypatch)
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


# ------------------------------------------------- 第二刀：桌宠 / 菜单两个域（2026-11-27）
#: 搬移前就在的页内标签（``SettingsTabContainer.addTab`` 的顺序即渲染顺序）。桌宠三张
#: 标签固定；菜单的「快捷启动」只在快捷启动模块激活时挂出，键名以下按 key 判。
_DESK_PET_TABS = ("显示与音乐", "动作与碰撞", "角色与素材")
_MENU_TABS = ("菜单编排", "快捷启动", "外观")
#: 每组按布局顺序的标题。高级组的标题在 disclosure 按钮上，普通组在 #sectionTitle 上。
_MENU_GROUPS = {
    "layout": ("内容与布局",),
    "launcher": ("已配置应用",),
    "appearance": ("菜单外观", "高级配色", "彩蛋入口"),
}
#: 桌宠「动作与碰撞」标签的六组（含两个没被模块门控过的固定组与两个 collision 组）。
_DESK_PET_MOTION_GROUPS = (
    "动画与移动",
    "拖拽与弹射",
    "边缘探头",
    "生小肥鱼",
    "多开碰撞",
    "碰撞参数（高级）",
)


def _open_dialog(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod.autostart_mod, "is_enabled", lambda: False)
    return settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)


def _domain_tabs(dialog, label: str) -> SettingsTabContainer:
    """按侧栏标题取域页里的页内标签容器（公开 seam：侧栏标题 + 页面栈）。"""
    index = next(i for i in range(dialog.sidebar.count())
                 if dialog.sidebar.item(i).text() == label)
    page = dialog.pages.widget(index)
    content = page.findChild(QScrollArea, "settingsScroll").widget()
    # 页内标签域的 scroll 内容就是标签容器本身（findChild 不含自身）。
    tabs = content if isinstance(content, SettingsTabContainer) else content.findChild(
        SettingsTabContainer, "settingsTaskTabs")
    assert tabs is not None, f"「{label}」域里没有页内标签容器"
    return tabs


def _tab_group_titles(tabs: SettingsTabContainer, key: str) -> list[str]:
    """某个标签页里按**布局顺序**排列的组标题（不是 child 顺序）。"""
    tabs.setCurrentKey(key)
    content = tabs.stack.currentWidget()
    titles = []
    for position in range(content.layout().count()):
        widget = content.layout().itemAt(position).widget()
        if not isinstance(widget, SettingsSection):
            continue
        if widget.toggle is not None:  # 高级组：标题在 disclosure 按钮上
            titles.append(widget.toggle.text())
            continue
        label = widget.findChild(QLabel, "sectionTitle")
        titles.append(label.text() if label is not None else "")
    return titles


def test_skeleton_calls_the_desk_pet_domain_module_and_keeps_the_domain_shape(tmp_path, monkeypatch):
    """桌宠域：骨架只剩一行委派，三张标签与组序逐字不变。"""
    calls = _spy(monkeypatch, deskpet_domain, "build_desk_pet_domain")
    dialog = _open_dialog(tmp_path, monkeypatch)
    try:
        assert len(calls) == 1, "桌宠域装配必须由 settings_domains.deskpet 完成且只做一次"
        assert calls[0][0] == (dialog,), "域模块的第一个参数就是宿主对话框"
        assert set(calls[0][1]) == {"claim", "page_content"}, (
            "认领/排布闭包必须由骨架传入（域模块不重建一份状态）"
        )
        tabs = _domain_tabs(dialog, "桌宠")
        assert tabs.labels() == _DESK_PET_TABS
        assert tabs.keys() == ("display_music", "motion_collision", "character_packs")
        # 「显示」恒是第一组；音乐关联的两组只在音乐模块激活时挂出（行已 claim）。
        expected_display = ["显示"]
        if _fa.is_active("music"):
            expected_display += ["音乐关联", settings_music.advanced_group_title(dialog)]
        assert _tab_group_titles(tabs, "display_music") == expected_display
        assert _tab_group_titles(tabs, "motion_collision") == list(_DESK_PET_MOTION_GROUPS)
        # 「角色与素材」的组由自己的模块（pet/character_packs_page.py）建，组名归它的
        # 用例持有；本域只负责把那张标签挂上来——空标签就是接线断了。
        assert _tab_group_titles(tabs, "character_packs"), "「角色与素材」标签页是空的"
    finally:
        dialog.close()
        app.processEvents()


def test_skeleton_calls_the_menu_domain_module_and_keeps_the_domain_shape(tmp_path, monkeypatch):
    """菜单域：骨架只剩一行委派，标签/组序与「内容自己声明更宽」的属性不变。"""
    calls = _spy(monkeypatch, menu_domain, "build_menu_domain")
    dialog = _open_dialog(tmp_path, monkeypatch)
    try:
        assert len(calls) == 1, "菜单域装配必须由 settings_domains.menu 完成且只做一次"
        assert calls[0][0] == (dialog,)
        assert set(calls[0][1]) == {"claim", "claim_prefix", "page_content"}
        tabs = _domain_tabs(dialog, "菜单")
        labels = tabs.labels()
        assert labels[0] == _MENU_TABS[0] and labels[-1] == _MENU_TABS[-1]
        for key, expected in _MENU_GROUPS.items():
            if key not in tabs.keys():
                # 只有「快捷启动」是条件标签（模块未激活时整张标签不挂出）
                assert key == "launcher", f"菜单域的标签 {key} 不该消失"
                continue
            assert _tab_group_titles(tabs, key) == list(expected)
        # 菜单域的内容列自己声明更宽的阅读宽度（骨架 _page_shell 读的就是这个属性）。
        assert tabs.property("contentMaxWidth") == menu_domain.MENU_CONTENT_MAX_WIDTH
    finally:
        dialog.close()
        app.processEvents()


def test_the_two_new_domains_still_round_trip_through_the_save_chain(tmp_path, monkeypatch):
    """两域的控件仍由骨架的 ``_write_config`` 写回（写盘 CAS 与写回面一字未动）。

    判据取**落盘后重新读取的值**（不是宿主手里那个对象），且正反各卷一次。两个键的
    落点不同，各按自己的真值源读：``collision_enabled`` 是每宠键
    （``pet_profiles.PER_PET_KEYS``），``Config.save`` 只把它写进 0 号槽档案——
    全局 config.json 里刻意不留这一键，否则档案就成了第二个全局真值源；用
    ``Config.get`` 读它只会拿到出厂默认值。``menu_easter_egg`` 是全局键，落在
    config.json。
    """
    dialog = _open_dialog(tmp_path, monkeypatch)
    try:
        profile_dir = dialog.config.dir
        collision_before = pet_profiles.read_slot_profile(
            profile_dir, 0).value("collision_enabled")
        egg_before = Config(base=tmp_path).get("menu_easter_egg")["enabled"]

        dialog.collision_enabled_check.setChecked(not collision_before)  # 桌宠 · 动作与碰撞
        dialog.egg_enabled_check.setChecked(not egg_before)              # 菜单 · 外观 · 彩蛋入口
        assert dialog._write_config() is True
        assert pet_profiles.read_slot_profile(
            profile_dir, 0).value("collision_enabled") == (not collision_before)
        assert Config(base=tmp_path).get("menu_easter_egg")["enabled"] == (not egg_before)

        dialog.collision_enabled_check.setChecked(collision_before)
        dialog.egg_enabled_check.setChecked(egg_before)
        assert dialog._write_config() is True
        assert pet_profiles.read_slot_profile(
            profile_dir, 0).value("collision_enabled") == collision_before
        assert Config(base=tmp_path).get("menu_easter_egg")["enabled"] == egg_before
    finally:
        dialog.close()
        app.processEvents()


#: 域模块只做认领与排布：出现这些字样就是在碰骨架状态（侧栏 / 页面栈 / 搜索索引 /
#: 写盘 —— 后者只有骨架的 ``_write_config`` 一个落点）。
_SHELL_STATE_TOKENS = (".sidebar", ".pages", "config.set(", "_write_config",
                       "_search_rows", "_retained_rows", "old_pages")


def _code_only(tree: ast.Module) -> str:
    """去掉注释与文档字符串之后的源码（``ast.unparse`` 不会吐注释）。

    域模块的**文档字符串里点名**「不读 ``old_pages``」「由骨架的 ``_write_config``
    写回」是它该写的话，不能因此判它碰了骨架状态——所以这里只看代码。
    """
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            body.pop(0)
    return ast.unparse(tree)


def test_the_new_domain_modules_only_own_claiming_and_arranging():
    """两个新域模块的接线契约（AST + 源码）：

    ① 只有一个 ``build_*`` 构建器，认领/排布闭包是**关键字参数**（骨架原样传入）；
    ② 代码里不碰骨架状态，也不在模块顶层 import ``pet.chat``（no-chat 打包纪律）。
    """
    expectations = (
        (deskpet_domain, {"claim", "page_content"}),
        (menu_domain, {"claim", "claim_prefix", "page_content"}),
    )
    for module, expected_params in expectations:
        tree = ast.parse(pathlib.Path(module.__file__).read_text(encoding="utf-8"))
        builders = [node for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name.startswith("build_")]
        assert len(builders) == 1, (
            f"{module.__name__}: 一个域模块只该有一个构建器，实际 "
            f"{[node.name for node in builders]}"
        )
        assert {arg.arg for arg in builders[0].args.kwonlyargs} == expected_params, (
            f"{module.__name__}: 认领/排布闭包必须是关键字参数（骨架原样传入）"
        )
        code = _code_only(tree)
        offenders = [token for token in _SHELL_STATE_TOKENS if token in code]
        assert not offenders, (
            f"{module.__name__}: 域模块不许碰骨架状态，命中了 {offenders}"
        )
        top_level_chat = [
            node.lineno for node in tree.body
            if isinstance(node, ast.ImportFrom) and "chat" in (node.module or "")
        ] + [
            node.lineno for node in tree.body
            if isinstance(node, ast.Import) and any("chat" in alias.name for alias in node.names)
        ]
        assert not top_level_chat, (
            f"{module.__name__}: 顶层 import pet.chat 会让 no-chat 打包变体的设置界面打不开"
        )
