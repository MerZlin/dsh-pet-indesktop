"""K3.2 恢复版助手工作台：样板的视觉与交互骨架子集 + 生产真实后端。"""

from __future__ import annotations

__all__ = ["K32RecoveredPanel"]


def __getattr__(name: str):
    if name == "K32RecoveredPanel":
        from .panel import K32RecoveredPanel

        return K32RecoveredPanel
    raise AttributeError(name)
