# -*- coding: utf-8 -*-
"""设置页「菜单」域装配体（C 线域拆分第二刀，接线契约同 ``ai.py``）。

**为什么是这一域**：域内同样是一个页内标签容器——「编排（放什么）/ 外观（长什么样）/
快捷启动（点开什么）」三件互斥任务。它只依赖两个认领闭包、排布闭包与
``settings_network.build_menu_rows``，不读 ``old_pages``、不碰搜索索引。

**认领顺序即契约**：``claim("context_menu_layout")`` / ``claim("quick_launch_apps")`` /
``claim("menu_*")`` / ``claim_prefix("egg_")`` 全部原地、原序执行；骨架里是**原地替换**
成一行调用，认领结果与「待分类（开发期）」成员不变。

**行从哪来**：菜单行与快捷启动编辑器由骨架建页时构造，网络那一组行由
``pet/settings_network.py`` 构造；本模块只认领与排布。

**不碰**：侧栏、页面栈、搜索索引与写盘——``context_menu_*`` / ``menu_easter_egg`` /
``quick_launch_apps`` 的键仍由骨架的 ``_write_config`` 写回（含布局与默认布局的比较）。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtWidgets import QWidget

from .. import feature_activation as _fa
from .. import settings_network
from ..settings_widgets import SettingRow, SettingsTabContainer

#: 骨架传进来的认领闭包：``claim("setting_id", ...)``。
Claim = Callable[..., list[SettingRow]]
#: 骨架传进来的前缀认领闭包：``claim_prefix("prefix")``。
ClaimPrefix = Callable[[str], list[SettingRow]]
#: 骨架传进来的排布闭包：``page_content([(组名, 行列表[, advanced]), ...])``。
PageContent = Callable[[Sequence[object]], QWidget]

#: 菜单域的内容列自己声明更宽的阅读宽度（骨架 ``_page_shell`` 读同一个属性）。
MENU_CONTENT_MAX_WIDTH = 1240


def build_menu_domain(
    dialog,
    *,
    claim: Claim,
    claim_prefix: ClaimPrefix,
    page_content: PageContent,
) -> SettingsTabContainer:
    """装配「菜单」域的页内标签：菜单编排 / 快捷启动 / 外观。"""
    menu = SettingsTabContainer(dialog)
    menu.addTab(
        "layout",
        "菜单编排",
        page_content(
            [
                ("内容与布局", claim("context_menu_layout") + settings_network.build_menu_rows(dialog)),
            ]
        ),
    )
    quick_launch_rows = claim("quick_launch_apps")  # 模块未激活也走这里：claim 防「待分类」
    if _fa.is_active("quick_launch"):
        menu.addTab("launcher", "快捷启动", page_content([("已配置应用", quick_launch_rows)]))
    menu.addTab(
        "appearance",
        "外观",
        page_content(
            [
                ("菜单外观", claim("menu_theme", "menu_density", "menu_radius", "menu_font", "menu_font_size", "menu_translucent", "menu_opacity")),
                (
                    "高级配色",
                    claim(
                        "light_background",
                        "light_foreground",
                        "light_hover",
                        "dark_background",
                        "dark_foreground",
                        "dark_hover",
                    ),
                    True,
                ),
                ("彩蛋入口", claim_prefix("egg_")),
            ]
        ),
    )
    menu.setProperty("contentMaxWidth", MENU_CONTENT_MAX_WIDTH)
    return menu
