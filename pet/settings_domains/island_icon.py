# -*- coding: utf-8 -*-
"""灵动岛「图标」下拉的项清单与回填/回写口径（issue #400 设置页那一半）。

**缺陷背景**：图标下拉只有 ``auto`` + 10 个 emoji，而配置里的 ``icon`` 还可以是
``img:<路径>`` 或裸图片路径（岛侧 ``pet/island/dynamic_island.py`` 认这两种写法）。
``ModernSelect.setCurrentData`` 找不到匹配项时**什么都不做**，控件就停在第 0 项
（``auto``）；旧保存链又按 ``currentData()`` 回写 ⇒ 用户只要在设置页点过一次保存，
手写的图片图标就被冲成 ``"auto"``（``pet/config.py`` 保留路径值之后这条更显眼）。

**本模块的口径**（P2-01：下拉显示的选中项必须就是存着的那个值）：

- 回填时配置值在项表里 → 选中该项；不在项表里（``img:`` / 裸路径 / 任意未列项取值）
  → 项表末尾补一个**合成项**「自定义图片（当前设置）」，它的 data 就是原值，并选中它。
  于是「看到的选中项」与「保存的值」是同一个东西，``settings_default_marks`` 按
  ``currentData()`` 比默认值也因此能正确点亮「已修改」。
- 用户从合成项切走（选 emoji / ``auto``）就按他选的写；合成项一直留在项表里，切回
  它仍回到原值。
- 用户没动下拉 → ``currentData()`` 本来就是原值，原样写回。

**为什么不再自己记「用户动过」**：把未列项投影成 ``auto`` 的旧实现只能靠 ``value()``
记住原值，还得在 ``setCurrentIndex`` 入口登记意图（``ModernSelect`` 在
``index == 当前 index`` 时不发 ``currentIndexChanged``，用户点 ``auto`` 会被误判成
「没动过」）。合成项让控件状态本身诚实，这层状态机就不需要了：``value()`` 直接读
``currentData()``。

**刻意不做的**：不新增「选择图片…」入口、不新增设置项；``auto`` 与 10 个 emoji 的
标签 / data 逐字不动（标签用中文而不是 emoji 字符：下拉框自己也会渲染 emoji，一样要付
DirectWrite 彩色字体栈的一次性税额，约 33MB）。合成项只在配置值是未列项取值时出现——
没有自定义图标的用户看到的项表与改动前逐项相同。控件宽度取
``max(默认 160, suggestedWidth())``：合成项文案比既有最长项长几个像素，不调宽就会被
自绘文本区裁掉末字（``ModernSelect.paintEvent`` 不带省略号、直接裁）。

**调用面**：``load()`` 只在对话框构建期由 :func:`build_select` 调一次（域重建只重挂既有控件，
不重新回填）。重复回填也安全：合成项按下标复用、只换 data，标签是通用的「当前设置」，不会
指向别的值。
"""

from __future__ import annotations

from PySide6.QtWidgets import QWidget

from ..settings_widgets import ModernSelect

#: 图标下拉的 ``(标签, 存进配置的 data)``。标签与 data 是既有口径，逐字不动。
ICON_CHOICES: tuple[tuple[str, str], ...] = (
    ("鱼本体头像（推荐）", "auto"),
    ("鲸鱼", "🐳"),
    ("小鱼", "🐟"),
    ("章鱼", "🐙"),
    ("海豹", "🦭"),
    ("企鹅", "🐧"),
    ("小猫", "🐱"),
    ("小狗", "🐶"),
    ("星星", "🌟"),
    ("闪电", "⚡"),
    ("爱心", "❤️"),
)

#: 未列项取值的合成项文案。必须写明「自定义」：它是用户「我设过自定义图标」的唯一
#: 可见证据；不带具体路径是有意的——路径长度不可控，写进去会被 160px 的控件裁掉。
CUSTOM_ITEM_LABEL = "自定义图片（当前设置）"

#: 下拉控件的既有宽度。
DEFAULT_WIDTH = 160


class IslandIconSelect(ModernSelect):
    """未列项取值以「自定义图片（当前设置）」合成项入表的图标下拉（见模块文档）。"""

    def __init__(self, parent: QWidget | None = None, *, width: int = DEFAULT_WIDTH) -> None:
        super().__init__(parent, width=width)
        self._custom_index: int | None = None

    def load(self, raw) -> None:
        """按配置回填：命中项就停在该项，未列项补一个 data 是原值的合成项并选中。"""
        original = str(raw or "auto")
        index = self.findData(original)
        self.setCurrentIndex(index if index >= 0 else self._custom_item(original))

    def _custom_item(self, original: str) -> int:
        """合成项的下标：没有就补一个，已经有了就只换它的 data（标签与位置不变）。"""
        if self._custom_index is None:
            self._custom_index = self.count()
            self.addItem(CUSTOM_ITEM_LABEL, original)
        else:
            self.setItemData(self._custom_index, original)
        return self._custom_index

    def value(self) -> str:
        """保存链取的值：当前选中项的 data（合成项就是原值）。"""
        return str(self.currentData() or "auto")


def build_select(
    parent: QWidget | None, raw, *, width: int = DEFAULT_WIDTH
) -> IslandIconSelect:
    """装配图标下拉并按配置值 ``raw`` 回填（骨架只调这一处）。"""
    select = IslandIconSelect(parent, width=width)
    for label, data in ICON_CHOICES:
        select.addItem(label, data)
    select.load(raw)
    # 装得下最长项（合成项比既有 11 项长一点时控件跟着变宽，不许裁字）
    select.setFixedWidth(max(width, select.suggestedWidth()))
    return select
