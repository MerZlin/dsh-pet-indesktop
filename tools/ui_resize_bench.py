# -*- coding: utf-8 -*-
"""AI 对话窗性能探针：``ChatWindow`` 内容轴与气泡重排开销。

只在本地跑，不进产品：``python tools/ui_resize_bench.py``。
本脚本不衡量 ``pet.assistant.AssistantPanel`` 肥鱼助手性能。
"""
from __future__ import annotations

import statistics
import sys
import tempfile
import time
from pathlib import Path

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pet.chat.widgets import ChatWindow  # noqa: E402
from pet.config import Config  # noqa: E402

SIZES = [(940, 680), (1200, 800), (860, 580), (1460, 900)]
ROUNDS = 30


def main() -> int:
    app = QApplication.instance() or QApplication([])
    base = Path(tempfile.mkdtemp(prefix="ui-bench-"))
    window = ChatWindow(Config(base), "shenshen")
    window.show()
    QTest.qWait(200)
    for index in range(12):
        window._add("user" if index % 2 else "assistant",
                    f"第 {index} 条消息：用来让重排真的有东西可排。" * 6)
    QTest.qWait(300)

    samples: list[float] = []
    for _ in range(ROUNDS):
        begin = time.perf_counter()
        for width, height in SIZES:
            window.resize(width, height)
            app.processEvents()
        samples.append((time.perf_counter() - begin) * 1000.0)
    samples.sort()
    print(f"每轮 {len(SIZES)} 次尺寸切换，{ROUNDS} 轮")
    print(f"p50 {statistics.median(samples):.2f}ms  "
          f"p95 {samples[int(len(samples) * 0.95)]:.2f}ms  "
          f"max {samples[-1]:.2f}ms")

    single: list[float] = []
    for _ in range(200):
        begin = time.perf_counter()
        window._apply_content_axis() if hasattr(window, "_apply_content_axis") \
            else window._update_bubble_widths()
        single.append((time.perf_counter() - begin) * 1000.0)
    single.sort()
    print(f"单次内容轴+重排 p50 {statistics.median(single):.3f}ms  "
          f"p95 {single[int(len(single) * 0.95)]:.3f}ms")
    window.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
