# -*- coding: utf-8 -*-
"""肥鱼助手（4.5.0）：独立入口的后端地基。

设计稿：`docs/ASSISTANT-SEPARATION-DESIGN-2026-10-24.md`。
本刀（S0–S2）只落"后端地基"：命名空间、存储视图、人设与 system 拼装。
**不含**面板/菜单/设置/工具装配——那些是 S3–S6。

**为什么本模块不做 `from .x import y` 式重导出**（与 `pet/chat/__init__.py` 的两行不同）：
`namespace` / `persona` / `prompt` 是纯逻辑（零 Qt、零磁盘、零网络），
只有 `session` 会用到 `pet.chat` 的存储层（那才拖 PySide6）。
在这里重导出 `session` 会让每一次 `import pet.assistant.persona` 都白付一份 Qt 导入，
也让"纯函数模块可在无 Qt 环境断言"这条纪律失效。子模块按需显式 import。
"""

from __future__ import annotations

__all__ = ["namespace", "persona", "prompt", "session"]
