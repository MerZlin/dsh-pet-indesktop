"""Modern desktop-pet context-menu implementation.

**顶层不再 import 菜单建造器（2026-10-30，助手启动卡顿第一刀）**：
以前这里的 ``from .modern import build_modern_menu`` 让**任何**对
``pet.context_menus`` 子模块的 import（例如 ``pet/chat/attachment_tray.py``
只要 ``icons.vector_widget_icon``）都先把 ``modern → registry → fun_entry →
shared → features`` 整条链拉起（实测 147.8 ms）。改成 PEP 562 模块级
``__getattr__`` 后，这条链只在**真的要建菜单**时才加载：

* ``from pet.context_menus import build_modern_menu``（``pet/context_menu.py``、
  ``pet/sprite_menu_facade.py``）行为不变，拿到的是同一个函数对象；
* ``from pet.context_menus import registry`` / ``icons`` 等子模块写法不受影响；
* ``available_ids`` 这类菜单投影仍然只有 ``registry`` 一份真值，门控不因此改变。
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = ["build_modern_menu"]

#: 名字 → 提供它的子模块。加载成功后写回 ``globals()``。
_LAZY_ATTRS: dict[str, str] = {
    "build_modern_menu": ".modern",
}


def __getattr__(name: str) -> Any:
    """PEP 562：首次访问才 import 提供该名字的子模块。"""
    module_name = _LAZY_ATTRS.get(name)
    if module_name is not None:
        value = getattr(importlib.import_module(module_name, __name__), name)
        globals()[name] = value  # 缓存：后续访问不再进这里
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
