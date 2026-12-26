# -*- coding: utf-8 -*-
"""Modern settings 主题 QSS 常量与组装。

从 modern_settings_dialog.py 纯机械搬移。``_system_dark`` / ``BROWSER_CONTROL_STYLESHEET``
由 ``pet/settings/primitives.py`` 定义（本节经兼容门面 ``pet.settings_widgets`` 取用，
既有调用面不变）；``_DARK_POPUP_OVERRIDE`` 属 ``pet/settings/popup.py``（本模块未引用）。
"""
from __future__ import annotations

from .settings_widgets import _system_dark, BROWSER_CONTROL_STYLESHEET


_DARK_OVERRIDE = """
QDialog { background: #202024; color: #e4e4e9; }
QFrame#sidebarPane { background: #26262b; border-right: 1px solid #34343a; }
QLabel#settingsVersion { color: #92929b; font-size: 11px; padding-top: 4px; }
QFrame#updateStatusCard, QFrame#updateNotesCard { background: #2a2a30; border: 1px solid #3a3a42; border-radius: 12px; }
QLabel#updateCurrentVersion, QLabel#updateNotesTitle { color: #f0f0f5; font-weight: 600; }
QLabel#updateStatus, QLabel#updateIntro, QLabel#updateNotes { color: #a8a8b0; }
QStackedWidget { background: #202024; }
QLineEdit#settingsSearch { background: #2e2e35; color: #e4e4e9; }
QPushButton#saveAndExit { color: #e4e4e9; }
QPushButton#saveAndExit:hover { background: #33333c; }
QListWidget#settingsSidebar::item { color: #b8b8c0; }
QListWidget#settingsSidebar::item:hover { background: #2e2e36; color: #f0f0f5; }
/* 选中指示：3px 强调色左条（蓝色保留给选中，见视觉规范；色值由
   SETTINGS_SELECTION_ACCENT 现算，浅色档为对比度压深过一档）。左侧内边距同步减 3px，
   文字位置与未选中行逐像素一致，选中时不会左右跳。声明顺序在 :hover 之后——悬停
   已选中行时仍按选中态画（同特异性下后者覆盖）。 */
QListWidget#settingsSidebar::item:selected {
    background: #3a3a46;
    color: #ffffff;
    border-left: 3px solid @selection-accent@;
    padding-left: 7px;
}
QWidget#settingsTaskTabBar {
    background: #292930;
    border: none;
    border-radius: 8px;
}
QPushButton#settingsTaskTab {
    min-height: 32px;
    padding: 0 16px;
    font-size: 13px;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    color: #aaaab3;
}
QPushButton#settingsTaskTab:hover { background: #33333b; color: #f0f0f5; }
QPushButton#settingsTaskTab:checked {
    background: #41414b;
    border-color: #50505b;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#settingsTaskTab:focus { border: 2px solid #0a84ff; }
QPushButton#settingsPageAnchor {
    min-height: 24px;
    padding: 0 10px;
    font-size: 12px;
    background: #2e2e35;
    border: 2px solid transparent;
    border-radius: 12px;
    color: #b8b8c0;
}
QPushButton#settingsPageAnchor:hover { background: #3a3a42; color: #f0f0f5; }
QPushButton#settingsPageAnchor:focus { border-color: #0a84ff; }
QLabel#pageTitle { color: #f0f0f5; }
QLabel#sectionTitle { color: #d8d8e0; }
QLabel#sectionDescription { color: #8e8e97; }
QFrame#settingsCard { background: #2a2a30; border: 1px solid #3a3a42; }
QFrame#cardSeparator { background: #33333a; }
QLabel#settingLabel { color: #e0e0e6; }
QLabel#settingHint { color: #9a9aa3; }
QLabel#quickLaunchName { color: #e0e0e6; }
QLabel#quickLaunchDetail, QLabel#quickLaunchCount, QLabel#quickLaunchEmpty,
QLabel#menuLayoutEditorLabel, QLabel#menuLayoutPreviewLabel,
QLabel#menuLayoutEditorHint { color: #a8a8b0; }
QLabel#quickLaunchEmpty { background: #26262c; border-color: #3c3c44; }
QFrame#menuLayoutEditorPanel, QFrame#menuLayoutPreviewPanel {
    background: #26262c; border: 1px solid #3c3c44; border-radius: 10px;
}
QFrame#imagePreviewDrawer {
    background: #242429; border: none; border-left: 1px solid #44444d;
}
QScrollArea#imagePreviewScroll, QScrollArea#imagePreviewScroll > QWidget > QWidget,
QWidget#imageMasonryFlow { background: transparent; }
QLabel#imagePreviewTitle { color: #f0f0f5; font-size: 16px; font-weight: 600; }
QLabel#imagePreviewCount, QLabel#imagePreviewPath { color: #9999a2; }
QLabel#imagePreviewEmpty { color: #9999a2; }
QPushButton#imagePreviewClose { background: transparent; border: none; font-size: 20px; }
QPushButton#imagePreviewClose:hover { background: #393940; }
QLabel#settingLabel:disabled, QLabel#settingHint:disabled { color: #66666e; }
SettingRow[searchMatch="true"], AuthorRow[searchMatch="true"] { background: #2c3a4e; }
QListWidget#quickLaunchList { background: #26262c; border: 1px solid #3c3c44; }
QListWidget#quickLaunchList::item:selected { background: #3a3a46; color: #ffffff; }
QTreeWidget#menuLayoutTree, QTreeWidget#menuLayoutPreview {
    background: #2a2a30;
    border-color: #3a3a42;
}
QTreeWidget#menuLayoutTree::item:hover { background: #303036; }
QTreeWidget#menuLayoutTree::item:selected { background: #3a3a46; color: #ffffff; }
QTreeWidget#menuLayoutTree QHeaderView::section {
    background: #303036;
    border-bottom-color: #404048;
    color: #a8a8b0;
}
QLabel#menuLayoutPreviewLabel { color: #a8a8b0; }
QMenu { background: #2a2a30; color: #e4e4e9; border: 1px solid #45454f; }
QMenu::item:selected { background: #3a3a46; }
QPushButton { background: #3a3a42; border: 1px solid #4a4a54; color: #e4e4e9; }
QPushButton:hover { background: #44444e; }
QPushButton#advancedSectionToggle {
    min-height: 40px; padding: 0 38px 0 14px; text-align: left;
    background: #2a2a30; border: 1px solid #3a3a42; border-radius: 10px;
    color: #e4e4e9; font-size: 13px; font-weight: 600;
}
QPushButton#advancedSectionToggle:hover { background: #303036; border-color: #45454d; }
QPushButton#advancedSectionToggle:focus { border: 2px solid #0a84ff; }
QLabel#disclosureChevron { color: #a8a8b0; font-size: 18px; background: transparent; }
QToolButton { color: #e4e4e9; }
QCheckBox, QRadioButton, QComboBox, QListWidget, QTreeWidget, QTableView { color: #e4e4e9; }
"""

_DARK_BROWSER_OVERRIDE = """
QLineEdit, QSpinBox, QDoubleSpinBox, QPlainTextEdit {
    background: #2e2e35; color: #e4e4e9; border: 1px solid #45454f;
}
QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover, QPlainTextEdit:hover { border-color: #56565f; }
QSpinBox::up-button, QDoubleSpinBox::up-button { border-left: 1px solid #45454f; border-bottom: 1px solid #45454f; }
QScrollBar::handle:vertical, QScrollBar::handle:horizontal { background: #55555e; }
QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover { background: #6a6a74; }
"""

#: 设置窗**选中态**的强调色（选中图标 ink 与侧栏那条 3px 左条共用这一个真值，深浅各一档）。
#:
#: 为什么浅色档不用规范色：``#0a84ff`` 落在浅色选中行底 ``#e3e5e8`` 上只有 **2.89:1**，
#: 达不到 WCAG 1.4.11 对图形对象要求的 3:1（同一底色上的 3px 左条同理）；压深到
#: ``#0a7ae8`` 后是 3.35:1。深色档 ``#0a84ff`` 落在 ``#3a3a46`` 上是 3.07:1，已达标，
#: 维持规范色不动。两档都只作用于**设置窗自己的选中态**：菜单与聊天窗拿不到 Selected
#: 图元（见 ``context_menus.icons._settings_icon_states``），焦点环仍用规范色
#: ``#0a84ff``（它落在白底/侧栏底色上，本来就 ≥3.6:1）。
SETTINGS_SELECTION_ACCENT: dict[bool, str] = {False: "#0a7ae8", True: "#0a84ff"}


def settings_selection_accent(dark: bool) -> str:
    """设置窗选中态（图标 ink / 侧栏 3px 左条）的强调色，与 QSS 同源。"""
    return SETTINGS_SELECTION_ACCENT[bool(dark)]


def settings_system_dark() -> bool:
    """设置窗「跟随系统」档的深浅判定。

    设置窗 QSS（``_settings_stylesheet``）与设置窗内的矢量图标共用这一个真值：图标在
    ``ModernSettingsDialog`` 应用主题**之前**就要渲染，那时窗口上还没有 ``settingsDark``，
    只能按本档兜底；两处若各判一次，"跟随系统"下迟早会 QSS/图标不一致。
    """
    return _system_dark()


#: 选中左条强调色在 QSS 字面量里的占位记号：组装时按档替换成 ``SETTINGS_SELECTION_ACCENT``
#: （图标 ink 用的也是这一个真值，两处不可能各说各话）。用 ``str.replace`` 而不是 ``str.format``
#: ——整份 QSS 满是 ``{}``。深浅两档各只有一条 ``::item:selected`` 规则，替换的是**完整规则**
#: 里的一个声明：不新增规则、不改规则顺序。
_SELECTION_BAR_TOKEN = "@selection-accent@"


def _settings_stylesheet(theme: str = "system") -> str:
    """浅色基础 QSS + 显式控件文字色补丁；深色系统时追加深色覆盖段。"""
    light_patch = """
        QPushButton { color: #202020; }
        QToolButton { color: #202020; }
        QCheckBox, QRadioButton, QComboBox, QListWidget, QTreeWidget, QTableView { color: #202020; }
    """
    base = _LIGHT_SETTINGS_STYLESHEET + light_patch
    dark = theme == "dark" or (theme == "system" and _system_dark())
    accent = settings_selection_accent(dark)
    if not dark:
        return (base + BROWSER_CONTROL_STYLESHEET).replace(_SELECTION_BAR_TOKEN, accent)
    return (base + _DARK_OVERRIDE + BROWSER_CONTROL_STYLESHEET
            + _DARK_BROWSER_OVERRIDE).replace(_SELECTION_BAR_TOKEN, accent)


_LIGHT_SETTINGS_STYLESHEET = """
QDialog {
    background: #fcfcfd;
    color: #202020;
    font-family: "SF Pro Text", ".AppleSystemUIFont", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#sidebarPane {
    background: #f7f7f8;
    border: none;
    border-right: 1px solid #e3e5e8;
}
QStackedWidget { background: #fcfcfd; }
QWidget#aiSettingsContent { background: transparent; }
QLineEdit#settingsSearch {
    min-height: 30px;
    padding: 0 8px;
    background: #f0f1f3;
    border: 1px solid transparent;
    border-radius: 15px;
    color: #202020;
}
QLineEdit#settingsSearch:focus {
    border: 2px solid #0a84ff;
    padding: 0 7px;
}
QPushButton#saveAndExit {
    min-height: 28px;
    padding: 2px 8px;
    text-align: left;
    background: transparent;
    border: none;
    border-radius: 8px;
    font-weight: 500;
}
QPushButton#saveAndExit:hover { background: #e9eaec; }
QLabel#searchStatus {
    padding: 0 5px;
    color: #777b80;
    font-size: 11px;
}
QLabel#settingsVersion { color: #8a8f96; font-size: 11px; padding-top: 4px; }
QFrame#updateStatusCard, QFrame#updateNotesCard { background: #ffffff; border: 1px solid #e2e4e8; border-radius: 12px; }
QLabel#updateCurrentVersion, QLabel#updateNotesTitle { color: #202124; font-weight: 600; }
QLabel#updateStatus, QLabel#updateIntro, QLabel#updateNotes { color: #62676d; }
QListWidget#settingsSidebar {
    background: transparent;
    border: none;
    outline: none;
    font-size: 13px;
    font-weight: 500;
}
QListWidget#settingsSidebar::item {
    min-height: 26px;
    padding: 4px 10px;
    border-radius: 9px;
    color: #4e4e4e;
}
QListWidget#settingsSidebar::item:hover {
    /* 悬停只是提示：贴向侧栏底色（#f7f7f8），不再和「已选中」(#e3e5e8) 抢同一档灰度。
       原先 #eceef1 与选中态只差 9/255，悬停行看起来就像被选中的那一行。 */
    background: #f1f2f4;
    color: #202020;
}
QWidget#settingsTaskTabBar {
    background: #f0f1f3;
    border: none;
    border-radius: 8px;
}
QPushButton#settingsTaskTab {
    min-height: 32px;
    padding: 0 16px;
    font-size: 13px;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    color: #60646a;
}
QPushButton#settingsTaskTab:hover { background: #e5e7ea; color: #202020; }
QPushButton#settingsTaskTab:checked {
    background: #ffffff;
    border-color: #d6d9de;
    color: #202020;
    font-weight: 600;
}
QPushButton#settingsTaskTab:focus { border: 2px solid #0a84ff; }
QPushButton#settingsPageAnchor {
    min-height: 24px;
    padding: 0 10px;
    font-size: 12px;
    background: #f0f1f3;
    border: 2px solid transparent;
    border-radius: 12px;
    color: #4e5257;
}
QPushButton#settingsPageAnchor:hover { background: #e5e7ea; color: #202020; }
QPushButton#settingsPageAnchor:focus { border-color: #0a84ff; }
QListWidget#settingsSidebar::item:selected {
    background: #e3e5e8;
    color: #171717;
    /* 选中指示：3px 强调色左条（蓝色保留给选中，见视觉规范；色值由
       SETTINGS_SELECTION_ACCENT 现算，浅色档为对比度压深过一档）。左侧内边距同步减 3px，
       文字位置与未选中行逐像素一致，选中时不会左右跳。声明顺序在 :hover 之后——悬停
       已选中行时仍按选中态画（同特异性下后者覆盖）。 */
    border-left: 3px solid @selection-accent@;
    padding-left: 7px;
}
QLabel#pageTitle {
    font-size: 22px;
    font-weight: 600;
    color: #171717;
}
QLabel#sectionTitle {
    font-size: 15px;
    font-weight: 600;
    padding-top: 6px;
    color: #2b2b2b;
}
QLabel#sectionDescription {
    font-size: 12px;
    color: #8a8d93;
}
QFrame#settingsCard {
    background: #ffffff;
    border: 1px solid #e2e4e8;
    border-radius: 12px;
}
QFrame#cardSeparator {
    background: #eceef1;
    border: none;
    margin-left: 14px;
    margin-right: 14px;
}
QLabel#settingLabel {
    font-size: 13px;
    font-weight: 500;
    color: #252525;
}
QLabel#settingHint {
    font-size: 12px;
    font-weight: 400;
    color: #777777;
}
QLabel#settingLabel:disabled, QLabel#settingHint:disabled { color: #a6a8ac; }
SettingRow[searchMatch="true"], AuthorRow[searchMatch="true"] {
    background: #eaf3ff;
    border-radius: 8px;
}
QScrollArea#settingsScroll, QScrollArea#settingsScroll > QWidget > QWidget {
    background: transparent;
}
QLabel#quickLaunchCount, QLabel#menuLayoutEditorLabel, QLabel#menuLayoutPreviewLabel,
QLabel#menuLayoutEditorHint {
    color: #6f7378;
    font-size: 12px;
    font-weight: 500;
    padding-left: 2px;
}
QLabel#quickLaunchName { color: #252525; font-size: 13px; font-weight: 500; }
QLabel#quickLaunchDetail { color: #777777; font-size: 11px; }
QLabel#quickLaunchEmpty {
    color: #777777;
    background: #fbfbfb;
    border: 1px dashed #d9d9d9;
    border-radius: 8px;
}
QListWidget#quickLaunchList {
    background: #fbfbfb;
    border: 1px solid #d9d9d9;
    border-radius: 8px;
    outline: none;
    padding: 3px;
}
QListWidget#quickLaunchList::item {
    min-height: 30px;
    padding: 3px 7px;
    border-radius: 6px;
}
QListWidget#quickLaunchList::item:selected { background: #e8e8e8; color: #202020; }
QLabel#menuLayoutEditorHint { font-weight: 400; }
QFrame#menuLayoutEditorPanel, QFrame#menuLayoutPreviewPanel {
    background: #fbfbfc;
    border: 1px solid #e2e4e8;
    border-radius: 10px;
}
QFrame#imagePreviewDrawer {
    background: #ffffff;
    border: none;
    border-left: 1px solid #d9dce1;
}
QScrollArea#imagePreviewScroll, QScrollArea#imagePreviewScroll > QWidget > QWidget,
QWidget#imageMasonryFlow { background: transparent; }
QLabel#imagePreviewTitle { color: #202124; font-size: 16px; font-weight: 600; }
QLabel#imagePreviewCount, QLabel#imagePreviewPath { color: #777b80; font-size: 11px; }
QLabel#imagePreviewEmpty { color: #777b80; }
QPushButton#imagePreviewClose { background: transparent; border: none; font-size: 20px; }
QPushButton#imagePreviewClose:hover { background: #eceef1; }
QTreeWidget#menuLayoutTree, QTreeWidget#menuLayoutPreview {
    background: #ffffff;
    border: 1px solid #e2e4e8;
    border-radius: 10px;
    outline: none;
    padding: 4px;
}
QTreeWidget#menuLayoutTree::item, QTreeWidget#menuLayoutPreview::item {
    min-height: 28px;
    padding: 1px 5px;
    border-radius: 6px;
}
QTreeWidget#menuLayoutTree::item:hover { background: #f4f5f6; }
QTreeWidget#menuLayoutTree::item:selected {
    background: #e9eef5;
    color: #202020;
}
QTreeWidget#menuLayoutPreview::item:hover { background: transparent; }
QTreeWidget#menuLayoutTree QHeaderView::section {
    min-height: 28px;
    padding: 0 8px;
    background: #f7f7f8;
    border: none;
    border-bottom: 1px solid #e8e9ec;
    color: #6f7378;
    font-size: 12px;
    font-weight: 500;
}
QMenu {
    background: #ffffff;
    color: #202020;
    border: 1px solid #d7d9dd;
    border-radius: 8px;
    padding: 4px;
}
QMenu::item { min-height: 26px; padding: 2px 24px 2px 10px; border-radius: 6px; }
QMenu::item:selected { background: #edf2f7; }
QMenu::item:disabled { color: #a6a8ac; }
QPushButton {
    min-height: 26px;
    padding: 1px 12px;
    background: #ffffff;
    border: 1px solid #d0d0d0;
    border-radius: 7px;
    font-weight: 500;
}
QPushButton:hover { background: #f0f0f0; }
QPushButton:focus {
    border: 2px solid #0a84ff;
    padding: 0 11px;
}
QPushButton[settingsMenuButton="true"] { padding-right: 26px; }
QPushButton[settingsMenuButton="true"]:focus { padding-right: 25px; }
QPushButton#advancedSectionToggle {
    min-height: 40px;
    padding: 0 38px 0 14px;
    text-align: left;
    background: #ffffff;
    border: 1px solid #e2e4e8;
    border-radius: 10px;
    color: #252525;
    font-size: 13px;
    font-weight: 600;
}
QPushButton#advancedSectionToggle:hover { background: #f7f7f8; border-color: #d7d9dd; }
QPushButton#advancedSectionToggle:focus { border: 2px solid #0a84ff; }
QLabel#disclosureChevron { color: #777b80; font-size: 18px; background: transparent; }
"""
