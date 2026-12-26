# -*- coding: utf-8 -*-
"""Modern settings 控件库：可复用的设置控件、装配脚手架及配套常量/helper。

实现在 ``pet/settings/``（``primitives`` / ``popup`` / ``shell`` / ``editors``），
本模块是**唯一的兼容导入面**：只做 re-export，不放实现。设置页、各能力域与用例
继续按 ``from .settings_widgets import ...`` 取名字，拆分对它们零影响。

分层（只许向下）：``primitives`` 只依赖 Qt，不 import 任何 ``settings_*`` 业务
模块；``popup`` → ``primitives``；``shell`` → Qt；``editors`` → ``primitives`` /
``popup`` / ``shell``。
"""
from __future__ import annotations

from .settings.primitives import (
    _system_font_families,
    _system_dark,
    BROWSER_CONTROL_SPEC,
    BROWSER_CONTROL_STYLESHEET,
    _widget_dark,
    ToggleSwitch,
    MasonryLayout,
    MasonryImageCard,
    MasonryFlow,
    ColorSwatchButton,
    ColorPicker,
    _draw_chevron,
    BrowserSpinBox,
    BrowserDoubleSpinBox,
    _line_edit,
)

from .settings.popup import (
    SETTINGS_POPUP_OBJECT_NAME,
    SETTINGS_POPUP_STYLESHEET,
    _DARK_POPUP_OVERRIDE,
    settings_popup_stylesheet,
    configure_settings_action_popup,
    SettingsPopupAction,
    SettingsPopupMenu,
    SettingsMenuButton,
    ModernSelect,
)

from .settings.shell import (
    SETTINGS_DOMAIN_NAV,
    SettingRow,
    ResponsiveActionRow,
    ResponsiveToggleActionRow,
    SettingsCard,
    SettingsDisclosureHeader,
    _section_description_label,
    SettingsSection,
    CollapsibleGroup,
    reveal_settings_row,
    _CurrentPageStack,
    SettingsTabContainer,
    _SettingsPageShell,
    CONTENT_READING_MAX_WIDTH,
    SIDEBAR_MIN_WIDTH,
    SIDEBAR_ICON_SIZE,
    SIDEBAR_ROW_HEIGHT,
    THEMED_ICON_ROLE,
    settings_sidebar_item,
    SAVE_EXIT_TOOLTIP,
    settings_save_exit_button,
    refresh_settings_icons,
    sidebar_content_width,
    SettingsSidebarPane,
    THEMED_ICON_REQUEST,
    vector_widget_icon,
)

from .settings.editors.resources import (
    IMAGE_NAME_FILTER,
    AUDIO_NAME_FILTER,
    ClickSoundPackPicker,
    ImagePreviewDrawer,
    ResourcePathPicker,
    CUSTOM_ICON_SUFFIXES,
)

from .settings.editors.quick_launch import (
    QuickLaunchItemRow,
    QuickLaunchEditor,
    DEFAULT_QUICK_LAUNCH_APPS,
    fitted_application_icon,
)


__all__ = (
    "_system_font_families",
    "_system_dark",
    "BROWSER_CONTROL_SPEC",
    "BROWSER_CONTROL_STYLESHEET",
    "_widget_dark",
    "ToggleSwitch",
    "MasonryLayout",
    "MasonryImageCard",
    "MasonryFlow",
    "ColorSwatchButton",
    "ColorPicker",
    "_draw_chevron",
    "BrowserSpinBox",
    "BrowserDoubleSpinBox",
    "_line_edit",
    "SETTINGS_POPUP_OBJECT_NAME",
    "SETTINGS_POPUP_STYLESHEET",
    "_DARK_POPUP_OVERRIDE",
    "settings_popup_stylesheet",
    "configure_settings_action_popup",
    "SettingsPopupAction",
    "SettingsPopupMenu",
    "SettingsMenuButton",
    "ModernSelect",
    "SETTINGS_DOMAIN_NAV",
    "SettingRow",
    "ResponsiveActionRow",
    "ResponsiveToggleActionRow",
    "SettingsCard",
    "SettingsDisclosureHeader",
    "_section_description_label",
    "SettingsSection",
    "CollapsibleGroup",
    "reveal_settings_row",
    "_CurrentPageStack",
    "SettingsTabContainer",
    "_SettingsPageShell",
    "CONTENT_READING_MAX_WIDTH",
    "SIDEBAR_MIN_WIDTH",
    "SIDEBAR_ICON_SIZE",
    "SIDEBAR_ROW_HEIGHT",
    "THEMED_ICON_ROLE",
    "settings_sidebar_item",
    "SAVE_EXIT_TOOLTIP",
    "settings_save_exit_button",
    "refresh_settings_icons",
    "sidebar_content_width",
    "SettingsSidebarPane",
    "THEMED_ICON_REQUEST",
    "vector_widget_icon",
    "IMAGE_NAME_FILTER",
    "AUDIO_NAME_FILTER",
    "ClickSoundPackPicker",
    "ImagePreviewDrawer",
    "ResourcePathPicker",
    "CUSTOM_ICON_SUFFIXES",
    "QuickLaunchItemRow",
    "QuickLaunchEditor",
    "DEFAULT_QUICK_LAUNCH_APPS",
    "fitted_application_icon",
)
