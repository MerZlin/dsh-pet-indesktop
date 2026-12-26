# -*- coding: utf-8 -*-
"""AI 对话窗截图探针：把 ``pet.chat.ChatWindow`` 真实渲染并存 PNG。

只用于 AI 对话窗视觉自审，**不是** ``pet.assistant.AssistantPanel`` 肥鱼助手
验收工具；肥鱼助手必须使用单独的面板探针。只看图片，不靠文件存在与否判定。

    QT_QPA_PLATFORM=offscreen python tools/ui_shot.py <输出目录> [宽x高 ...]
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pet.chat.widgets import ChatWindow  # noqa: E402
from pet.config import Config  # noqa: E402

USER_TEXT = "帮我把 voices.py 里的默认音色换掉，顺便说明为什么原先那个不合适。"
ASSISTANT_TEXT = (
    "先看了下现状：默认音色写死在三个地方，改一处会漏两处。\n\n"
    "处理顺序：\n\n"
    "1. 把默认值收敛到 `settings_voice.py` 一处真源；\n"
    "2. 兼容旧配置——读盘时缺键才落默认，不回写覆盖用户选择；\n"
    "3. 通道侧只读归一结果。\n\n"
    "```python\nDEFAULT_VOICE = \"zh-CN-XiaoxiaoNeural\"\n\n"
    "def resolve_voice(config):\n"
    "    return config.get(\"voice\", DEFAULT_VOICE)\n```\n\n"
    "这是一段较长的中文正文，用来检查行宽是否落在 65–75 字之间、行高是否让长段"
    "落行时仍然好读。多余的空行和过长的行都会让读者丢行，所以这里刻意写长一点，"
    "一直写到换行为止，看看实际渲染出来的宽度与行距。"
)


def build(app: QApplication, base: Path, width: int, height: int, out: Path) -> None:
    from PySide6.QtCore import Qt

    window = ChatWindow(Config(base), "shenshen")
    # WA_DontShowOnScreen：在真实平台上渲染（字体、DPI、绘制都走真实路径），
    # 但不把窗口映射到用户桌面。offscreen QPA 拿不到系统中文字体，截图会全是方块。
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.resize(width, height)
    window.show()
    app.processEvents()
    window._add("user", USER_TEXT)
    window._add("assistant", ASSISTANT_TEXT)
    from PySide6.QtTest import QTest

    # 气泡高度要等布局与 content-height 定时器都跑完，否则 grab 到的是未排版的一行。
    for _ in range(6):
        QTest.qWait(120)
        app.processEvents()
    margins = window.message_host_layout.contentsMargins()
    bubble = window._bubbles[-1]
    print(f"{width}x{height}: 轴边距 {margins.left()}/{margins.right()} "
          f"气泡宽 {bubble.width()} viewport {window.scroll.viewport().width()}")
    path = out / f"chat-{width}x{height}.png"
    window.grab().save(str(path))
    print(f"  -> {path}")
    window.close()
    app.processEvents()


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ".scratch/ui-shots")
    out.mkdir(parents=True, exist_ok=True)
    sizes = []
    for spec in sys.argv[2:]:
        width, _, height = spec.partition("x")
        sizes.append((int(width), int(height)))
    sizes = sizes or [(940, 680), (1200, 800), (860, 580)]
    app = QApplication.instance() or QApplication([])
    base = Path(tempfile.mkdtemp(prefix="ui-shot-"))
    for width, height in sizes:
        build(app, base, width, height, out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
