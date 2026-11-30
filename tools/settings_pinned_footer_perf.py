# -*- coding: utf-8 -*-
"""设置页性能探针：打开耗时 / 模型页切换耗时（行数 ×）/ 页脚几何 / 内存。

跑法（每次一个进程，避免上一轮状态影响计时）：

    QT_QPA_PLATFORM=offscreen python tools/settings_pinned_footer_perf.py

B7b 用它做过一次 A/B：同一份脚本分别在「页脚钉在底部」与「页脚在页内」两种产品上
各跑一遍，就是 `docs/PR-REPORT-ASSISTANT-SETTINGS-REBUILD-2026-11-21.md` §三的两张表。
今天它仍然可跑：`geometry` 那几行是「保存按钮在不在首屏、滚动前后动没动」的可复算证据，
`switch_to_models` 三段是「行数 × 渲染耗时」的边际。
"""

from __future__ import annotations

import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import psutil  # noqa: E402
from PySide6.QtCore import QPoint  # noqa: E402

from pet.assistant.harness_config import HarnessConfigLink  # noqa: E402
from pet.assistant.panel import AssistantPanel  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_ai_window_entry import FakeConnection, add_model  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred, app  # noqa: E402

BASE = Path(os.environ.get("TEMP", ".")) / "b7b-perf"
OPEN_RUNS = 15
SWITCH_RUNS = 9
MEM_CYCLES = 30


def fresh_panel(path: Path, width: int = 1440, height: int = 900) -> AssistantPanel:
    config = Config(base=path)
    config.set("assistant_harness_engine", "off")
    panel = AssistantPanel(config, service=_FakeService())
    panel._config_link = lambda: HarnessConfigLink(lambda: FakeConnection())
    panel.resize(width, height)
    panel.show()
    app.processEvents()
    return panel


def rss_mb() -> float:
    process = psutil.Process()
    return process.memory_info().rss / (1024 * 1024)


def measure_open(path: Path) -> list[float]:
    """开设置页 → 回对话，一次一个循环；返回每次 open_settings 的墙钟毫秒。"""
    panel = fresh_panel(path)
    samples = []
    try:
        for _ in range(OPEN_RUNS):
            panel.back_to_conversation()
            app.processEvents()
            start = time.perf_counter()
            panel.open_settings()
            app.processEvents()
            samples.append((time.perf_counter() - start) * 1000)
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
    return samples


def measure_switch(path: Path, models: int) -> list[float]:
    """切到「模型」页（含列表重画）的墙钟毫秒，N 个模型。"""
    panel = fresh_panel(path)
    try:
        panel.open_settings()
        app.processEvents()
        host = panel.settings_host
        window = host.ai_window()
        host.select("models")
        app.processEvents()
        for index in range(max(0, models - 1)):
            add_model(window, f"perf-model-{index}")
        app.processEvents()
        samples = []
        for _ in range(SWITCH_RUNS):
            host.select("exec")
            app.processEvents()
            start = time.perf_counter()
            host.select("models")
            app.processEvents()
            samples.append((time.perf_counter() - start) * 1000)
        return samples
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def geometry(path: Path, width: int, models: int) -> dict:
    """页脚的几何（两档宽度都要）。

    2026-11-25：模型页不再有保存按钮，页脚里那一枚是「保存密钥」（有密钥待写才出现）。
    所以量的是**页脚条自己**在视口里的位置——它才是"钉在底部"的那一格。
    """
    panel = fresh_panel(path, width=width)
    try:
        panel.open_settings()
        app.processEvents()
        host = panel.settings_host
        window = host.ai_window()
        host.select("models")
        app.processEvents()
        for index in range(max(0, models - 1)):
            add_model(window, f"geo-model-{index}")
        app.processEvents()
        viewport = host._body.viewport()
        scroll = window.model_scroll
        bar = scroll.verticalScrollBar()
        save = window.model_footer
        bar.setValue(0)
        app.processEvents()
        top = save.mapTo(viewport, QPoint(0, 0)).y()
        bar.setValue(bar.maximum())
        app.processEvents()
        scrolled = save.mapTo(viewport, QPoint(0, 0)).y()
        return {
            "width": width,
            "models": models,
            "viewport_h": viewport.height(),
            "scroll_viewport_h": scroll.viewport().height(),
            "scroll_max": bar.maximum(),
            "page_h": window.model_page.height(),
            "footer_y": top,
            "footer_h": save.height(),
            "footer_y_scrolled": scrolled,
        }
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def measure_memory(path: Path) -> tuple[float, float]:
    """开/关设置页 MEM_CYCLES 次前后的 RSS（MB）+ 一次 gc。"""
    import gc

    panel = fresh_panel(path)
    try:
        for _ in range(5):
            panel.open_settings()
            app.processEvents()
            panel.back_to_conversation()
            app.processEvents()
        gc.collect()
        app.processEvents()
        start = rss_mb()
        for _ in range(MEM_CYCLES):
            panel.open_settings()
            app.processEvents()
            panel.back_to_conversation()
            app.processEvents()
        gc.collect()
        app.processEvents()
        return start, rss_mb()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


def main() -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    print(f"python={sys.version.split()[0]} psutil={psutil.__version__} "
          f"platform={app.platformName()} dpr={app.primaryScreen().devicePixelRatio()}")
    opens = measure_open(BASE / "open")
    print(f"open_settings ms  n={len(opens)} median={statistics.median(opens):.1f} "
          f"min={min(opens):.1f} max={max(opens):.1f}")
    for models in (1, 7, 20):
        samples = measure_switch(BASE / f"switch{models}", models)
        print(f"switch_to_models ms models={models:2d} n={len(samples)} "
              f"median={statistics.median(samples):.1f} min={min(samples):.1f} "
              f"max={max(samples):.1f}")
    for width in (940, 1440):
        for models in (1, 7):
            print("geometry", geometry(BASE / f"geo{width}-{models}", width, models))
    start, end = measure_memory(BASE / "mem")
    print(f"rss MB after 5 cycles={start:.1f} after {MEM_CYCLES} more={end:.1f} "
          f"delta={end - start:+.1f}")


if __name__ == "__main__":
    main()
