# -*- coding: utf-8 -*-
"""助手面板（`AssistantPanel`）性能探针：构建 / 布局 / 重绘 / 整页切换 / 滚轮滚动。

用途：给 4.5.0 收口留一份**可复现的数字**（不是形容词）。不联网、不跑真实模型：服务面
用 `tests/test_assistant_panel._FakeService`（与测试同一套信号），面板走真实 QPA
（`QT_QPA_PLATFORM=windows` + `WA_DontShowOnScreen`：真字体、真 DPI、真绘制，但不把窗口
映射到桌面）。

测什么、怎么测（方法写死在这里，报告里照抄）：

1. **首次构建**：`AssistantPanel(config, service=...)` 构造耗时。每档 5 次（每次都是新的
   临时 `Config` 目录 + 新的假 service），给中位数与 p95；另记一次"构建 + 首次 show +
   首帧事件循环跑完"，因为用户看到的是这一下。进程里第一次构建会带模块 import 冷成本，
   单独记在 `冷启动首次构建` 一行。
2. **三次布局/重绘**：同一块面板上依次把内容换成 空态 → 单轮完成 → 长文（含代码块）。
   每次记两个数：`apply_ms`（触发内容变更 → 事件循环跑到布局稳定，判据是消息区高度与
   纵向滚动条上限连续 3 拍不变）与 `grab_ms`（`QWidget.grab()` 把整窗重画进 pixmap）。
   `grab` 是整窗全量重绘，比"只重画脏区"更贵，属**上界**。
3. **整页切换（A1）**：`open_settings()` / `back_to_conversation()` / `open_task_log()`
   各一次（首次进页含那一页内容的懒建）与第二次进页（热）。顺带记 A1 的四条硬指标：
   内容列宽（`min(760, 可用−48)`）、空闲周期 timer 数、辅助页显示时的视觉 timer 数、
   滚动期间窗口浮层重摆次数（`_layout_floating` 调用计数）。
4. **长文滚动**：往消息区视口投递**真实 `QWheelEvent`**（angleDelta +120，向上），
   每步记 `dispatch_ms`（投递 + 事件循环跑完）；同时在视口、消息体与各气泡上装事件
   过滤器数 `QEvent.Type.Paint`，每步再强制 `viewport.repaint()` 记 `paint_ms`
   （同步重绘的纯绘制时间）。两种方法都给，因为单看任何一种都会漏掉一半的事实
   （Qt 的滚动优化会位块搬移、把多次滚动合并成一次 paint）。
5. **内容列宽度**：视口宽、内容轴、`_sync_bubble_widths()` 的可用宽度、每格气泡实宽。

用法：

    QT_QPA_PLATFORM=windows python tools/assistant_ui_perf.py [宽x高 ...]

默认三档 860x580、940x680、1200x800。只打印表格，不写任何文件、不改产品代码。
"""
from __future__ import annotations

import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

# 必须在 import 测试模块之前钉死平台（测试模块顶部会 setdefault offscreen）。
os.environ["QT_QPA_PLATFORM"] = "windows"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import PySide6  # noqa: E402

from pet.assistant import theme as asst_theme  # noqa: E402
from tests.test_assistant_panel import _panel, _pump_deferred, app  # noqa: E402

DEFAULT_SIZES = ((860, 580), (940, 680), (1200, 800))
BUILD_REPEATS = 5
SCROLL_STEPS = 24

USER_TEXT = "帮我把 voices.py 里的默认音色换掉，顺便说明为什么原先那个不合适。"
SHORT_REPLY = (
    "先看了下现状：默认音色写死在三个地方（托盘菜单、设置页、合成入口），"
    "改一处会漏两处。\n\n"
    "建议收敛到 `settings_voice.py` 一处真源，另外两处只读归一结果。"
)
LONG_REPLY = (
    "先看了下现状：默认音色写死在三个地方，改一处会漏两处。\n\n"
    "处理顺序：\n\n"
    "1. 把默认值收敛到 `settings_voice.py` 一处真源；\n"
    "2. 兼容旧配置——读盘时缺键才落默认，不回写覆盖用户选择；\n"
    "3. 通道侧只读归一结果。\n\n"
    "```python\n"
    "DEFAULT_VOICE = \"zh-CN-XiaoxiaoNeural\"\n\n"
    "def resolve_voice(config):\n"
    "    return config.get(\"voice\", DEFAULT_VOICE)\n"
    "```\n\n"
    + ("这是一段较长的中文正文，用来检查行宽是否落在 65–75 字之间、行高是否让长段"
       "落行时仍然好读。多余的空行和过长的行都会让读者丢行，所以这里刻意写长一点，"
       "一直写到换行为止，看看实际渲染出来的宽度与行距。段落里再夹一处行内代码 "
       "`pytest -q tests/test_voice.py`，确认等宽片段不会把行高顶开。\n\n") * 4
    + "最后一件事：改完记得跑一遍 `pytest -q tests/test_voice.py`。"
)


# ---------------------------------------------------------------- 计时工具
def ms(seconds: float) -> float:
    return round(seconds * 1000.0, 2)


def now() -> float:
    return time.perf_counter()


def settle(times: int = 4, interval_ms: int = 100) -> None:
    for _ in range(times):
        QTest.qWait(interval_ms)
        app.processEvents()


def settle_until_stable(probe, budget: float = 4.0) -> tuple[float, object]:
    """跑到 `probe()` 连续三拍不变（布局真的停了），返回 `(耗时 ms, 末值)`。"""
    started = now()
    deadline = started + budget
    last: object = object()
    stable = 0
    value: object = None
    while now() < deadline:
        app.processEvents()
        value = probe()
        if value == last:
            stable += 1
            if stable >= 3:
                break
        else:
            stable = 0
            last = value
        time.sleep(0.002)
    return ms(now() - started), value


def percentile(values: list[float], fraction: float) -> float:
    """最近的秩法 p95（样本 5 个时取最大值，宁高不低）。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(fraction * len(ordered))) - 1))
    return ordered[index]


def summarize(values: list[float]) -> dict:
    return {
        "n": len(values),
        "median": round(statistics.median(values), 2) if values else 0.0,
        "p95": round(percentile(values, 0.95), 2),
        "min": round(min(values), 2) if values else 0.0,
        "max": round(max(values), 2) if values else 0.0,
    }


# ---------------------------------------------------------------- 面板与内容
def fresh_panel(width: int, height: int, *, show: bool = True):
    base = Path(tempfile.mkdtemp(prefix=f"perf-{width}x{height}-"))
    started = now()
    panel, service, cfg = _panel(base)
    build_ms = ms(now() - started)
    first_frame_ms = None
    if show:
        started = now()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        panel.resize(width, height)
        panel.show()
        app.processEvents()
        first_frame_ms = ms(now() - started)
    return panel, service, cfg, build_ms, first_frame_ms


def layout_probe(panel):
    """布局稳定的判据：消息体高度 + 纵向滚动条上限 + 视口宽三元组。"""
    bar = panel.conversation.verticalScrollBar()
    return (panel.conversation_body.height(), bar.maximum(),
            panel.conversation.viewport().width())


def drive_turn(panel, service, text: str, reply: str) -> float:
    """发一轮并把假 service 推到终态，返回"投递 + 事件循环跑到布局稳定"的耗时。"""
    started = now()
    panel.set_input_text(text)
    panel.send_message()
    rid = service.sent[-1][2]
    service.started.emit(rid)
    app.processEvents()
    service.finished.emit(rid, reply)
    settle_until_stable(lambda: layout_probe(panel))
    return ms(now() - started)


class PaintCounter(QObject):
    """数 `QEvent.Type.Paint`：Qt 自己的重绘次数（滚动优化会把它折成少数几次）。"""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def eventFilter(self, obj, event):  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Paint:
            self.count += 1
        return False


def watch_paint(panel) -> tuple[PaintCounter, list]:
    counter = PaintCounter()
    targets = [panel, panel.conversation.viewport(), panel.conversation_body,
               panel.conversation_stack]
    targets.extend(panel._bubbles)
    for target in targets:
        target.installEventFilter(counter)
    return counter, targets


def column_widths(panel) -> dict:
    margins = panel.conversation_layout.contentsMargins()
    viewport = panel.conversation.viewport().width()
    available = max(0, viewport - margins.left() - margins.right() - 8)
    bubbles = panel._bubbles
    stack_w = panel.page_stack.width()
    return {
        "panel_w": panel.width(),
        "panel_h": panel.height(),
        "main_w": panel.main_frame.width(),
        "page_stack_w": stack_w,
        "viewport_w": viewport,
        "axis": [margins.left(), margins.right()],
        "content_column_w": available,
        "content_column_target": min(asst_theme.CONTENT_COLUMN_MAX,
                                     max(0, stack_w - 2 * asst_theme.CONTENT_AXIS_MIN)),
        "bubble_rows": [bubble.width() for bubble in bubbles],
        "bubble_surfaces": [bubble.surface.width() for bubble in bubbles],
        "bubble_heights": [bubble.surface.height() for bubble in bubbles],
        "body_h": panel.conversation_body.height(),
        "scroll_max": panel.conversation.verticalScrollBar().maximum(),
    }


# ---------------------------------------------------------------- 单项测量
def measure_builds(width: int, height: int) -> dict:
    builds: list[float] = []
    frames: list[float] = []
    for _ in range(BUILD_REPEATS):
        panel, _service, _cfg, build_ms, first_frame_ms = fresh_panel(width, height)
        builds.append(build_ms)
        frames.append(first_frame_ms or 0.0)
        panel.close()
        _pump_deferred()
    return {"build": summarize(builds), "build_raw": builds,
            "first_frame": summarize(frames)}


def measure_progression(width: int, height: int) -> dict:
    panel, service, _cfg, _build_ms, _frame_ms = fresh_panel(width, height)
    settle(4, 100)
    result: dict = {}
    try:
        result["apply_empty_ms"] = settle_until_stable(lambda: layout_probe(panel))[0]
        started = now()
        panel.grab()
        result["grab_empty_ms"] = ms(now() - started)

        result["apply_single_ms"] = drive_turn(panel, service, USER_TEXT, SHORT_REPLY)
        settle(3, 100)
        started = now()
        panel.grab()
        result["grab_single_ms"] = ms(now() - started)

        result["apply_long_ms"] = drive_turn(
            panel, service, "再展开讲讲，并把改法写成代码。", LONG_REPLY)
        settle(5, 100)
        started = now()
        panel.grab()
        result["grab_long_ms"] = ms(now() - started)

        result.update(column_widths(panel))

        # 整页切换（A1）：首次进页含该页内容的懒建，第二次是热路径
        started = now()
        panel.open_settings()
        result["settings_open_first_ms"] = settle_until_stable(
            lambda: panel.current_page() == "settings")[0]
        result["settings_open_first_total_ms"] = ms(now() - started)
        started = now()
        panel.back_to_conversation()
        result["settings_back_ms"] = ms(now() - started)
        started = now()
        panel.open_settings()
        result["settings_open_warm_ms"] = ms(now() - started)
        panel.back_to_conversation()
        app.processEvents()

        started = now()
        panel.open_task_log()
        result["tasklog_open_first_ms"] = settle_until_stable(
            lambda: panel.current_page() == "task_log")[0]
        result["tasklog_open_first_total_ms"] = ms(now() - started)
        started = now()
        panel.back_to_conversation()
        result["tasklog_back_ms"] = ms(now() - started)
        started = now()
        panel.open_task_log()
        result["tasklog_open_warm_ms"] = ms(now() - started)
        panel.back_to_conversation()
        app.processEvents()
        settle(2, 100)
        result.update(a1_gate_facts(panel))

        result.update(measure_scroll(panel))
    finally:
        panel.close()
        _pump_deferred()
    return result


def a1_gate_facts(panel) -> dict:
    """A1 的四条硬指标：内容列 / 空闲 timer / 辅助页视觉 timer / 浮层重摆次数。

    全部是**实测**：内容列取布局后的真实内边距，timer 数取 `findChildren(QTimer)` 里
    `isActive()` 的那一批，浮层重摆用临时替换 `_layout_floating` 计数（滚动期间必须是
    0——那正是"普通对话回到布局管理器"的证据）。
    """
    from PySide6.QtCore import QTimer as _QTimer

    def active_timers():
        return [timer for timer in panel.findChildren(_QTimer) if timer.isActive()]

    margins = panel.conversation_layout.contentsMargins()
    stack_w = panel.page_stack.width()
    facts = {
        "idle_active_timers": [(t.objectName(), t.interval(), t.isSingleShot())
                               for t in active_timers()],
        "idle_periodic_timers": [t.interval() for t in active_timers()
                                 if not t.isSingleShot()],
        "content_column_w": stack_w - margins.left() - margins.right(),
        "content_column_target": min(asst_theme.CONTENT_COLUMN_MAX,
                                     max(0, stack_w - 2 * asst_theme.CONTENT_AXIS_MIN)),
        "axis": [margins.left(), margins.right()],
    }

    calls: list[int] = []
    real = panel._layout_floating
    panel._layout_floating = lambda: calls.append(1)
    try:
        bar = panel.conversation.verticalScrollBar()
        start = bar.value()
        for value in range(0, min(bar.maximum(), 400), 40):
            bar.setValue(value)
            app.processEvents()
        bar.setValue(start)
        app.processEvents()
        facts["layout_floating_calls_during_scroll"] = len(calls)
        calls.clear()
        panel.resize(panel.width() + 20, panel.height())
        app.processEvents()
        facts["layout_floating_calls_on_resize"] = len(calls)
        calls.clear()
        panel.open_settings()
        app.processEvents()
        panel.back_to_conversation()
        app.processEvents()
        facts["layout_floating_calls_on_page_round_trip"] = len(calls)
    finally:
        panel._layout_floating = real

    # 辅助页显示时的视觉 timer：先在对话页**真的跑一轮**把脉冲/转圈点起来，
    # 再进页看它们是不是归零（没有回合在跑时"零"是个空话，不能当证据）。
    service = getattr(panel, "service", None)
    rid = ""
    if service is not None:
        panel.set_input_text("探针：量辅助页的视觉 timer")
        panel.send_message()
        if service.sent:
            rid = service.sent[-1][2]
            service.started.emit(rid)
            service.activity.emit(rid, "status", "🖥️ 正在跑一条命令：pytest -q")
            service.activity.emit(rid, "status", "📁 正在查看目录：下载")
            app.processEvents()
    facts["conversation_active_visual_timers"] = [
        timer.interval() for timer in panel._visual_timers() if timer.isActive()]
    panel.open_settings()
    app.processEvents()
    facts["aux_active_visual_timers"] = [
        timer.interval() for timer in panel._visual_timers() if timer.isActive()]
    facts["aux_page"] = panel.current_page()
    facts["aux_busy_text"] = panel.page_busy_text()
    # 后台还在跑：新到的播报不许把视觉 timer 重新点起来
    if service is not None and rid:
        service.activity.emit(rid, "status", "✍️ 正在写 归档清单.md")
        app.processEvents()
        facts["aux_active_visual_timers_after_activity"] = [
            timer.interval() for timer in panel._visual_timers() if timer.isActive()]
    panel.back_to_conversation()
    app.processEvents()
    facts["conversation_visual_timers_after_return"] = [
        timer.interval() for timer in panel._visual_timers() if timer.isActive()]
    if service is not None and rid:
        service.stopped.emit(rid)
        app.processEvents()
    facts["rid"] = rid
    facts["service"] = type(service).__name__ if service is not None else ""

    # 30 次进页/返回：同类控件数必须回到平台值
    def census() -> dict:
        out: dict = {}
        for widget in panel.findChildren(object):
            name = type(widget).__name__
            out[name] = out.get(name, 0) + 1
        return out

    baseline = census()
    for _ in range(30):
        for opener in (panel.open_settings, panel.open_task_log, panel.open_history):
            opener()
            app.processEvents()
            panel.back_to_conversation()
            app.processEvents()
    after = census()
    facts["widgets_after_30_round_trips"] = sum(after.values())
    facts["widgets_baseline"] = sum(baseline.values())
    facts["widgets_grew"] = {key: (baseline.get(key, 0), after.get(key, 0))
                             for key in set(baseline) | set(after)
                             if baseline.get(key, 0) != after.get(key, 0)}
    return facts


def measure_scroll(panel) -> dict:
    """长文滚动：投递真实 QWheelEvent（向上），逐步计时 + 数 paint + 强制重绘。"""
    viewport = panel.conversation.viewport()
    bar = panel.conversation.verticalScrollBar()
    bar.setValue(bar.maximum())
    app.processEvents()
    counter, targets = watch_paint(panel)
    step_ms: list[float] = []
    paint_ms: list[float] = []
    paint_events: list[int] = []
    start_value = bar.value()
    for _ in range(SCROLL_STEPS):
        before = counter.count
        center = QPointF(viewport.rect().center())
        global_center = QPointF(viewport.mapToGlobal(viewport.rect().center()))
        event = QWheelEvent(
            center, global_center, QPoint(0, 0), QPoint(0, 120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
            Qt.MouseEventSource.MouseEventNotSynthesized)
        started = now()
        QApplication.sendEvent(viewport, event)
        app.processEvents()
        step_ms.append(ms(now() - started))
        paint_events.append(counter.count - before)
        started = now()
        viewport.repaint()
        paint_ms.append(ms(now() - started))
        if bar.value() <= bar.minimum():
            break
    for target in targets:
        target.removeEventFilter(counter)
    return {
        "scroll_steps": len(step_ms),
        "scroll_from_value": start_value,
        "scroll_to_value": bar.value(),
        "scroll_step": summarize(step_ms),
        "scroll_repaint": summarize(paint_ms),
        "scroll_paint_events": paint_events,
        "scroll_paint_event_total": sum(paint_events),
    }


# ---------------------------------------------------------------- 表格输出
def table(title: str, header: list[str], rows: list[list[str]]) -> None:
    widths = [len(cell) for cell in header]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def line(cells):
        return "  ".join(cell.ljust(widths[index]) for index, cell in enumerate(cells))

    print(f"\n== {title} ==")
    print(line(header))
    print(line(["-" * width for width in widths]))
    for row in rows:
        print(line(row))


def main() -> int:
    sizes = []
    for spec in sys.argv[1:]:
        width, _, height = spec.partition("x")
        sizes.append((int(width), int(height)))
    sizes = sizes or list(DEFAULT_SIZES)

    print(f"QPA={os.environ.get('QT_QPA_PLATFORM')} 生效平台={QApplication.platformName()} "
          f"python={sys.version.split()[0]} PySide6={PySide6.__version__}")
    print(f"字体 sans={asst_theme.sans_family()} mono={asst_theme.mono_family()}")
    print(f"构建重复 {BUILD_REPEATS} 次/档，滚动 {SCROLL_STEPS} 步上限/档，"
          f"尺寸 {sizes}")

    # 进程冷启动的第一次构建（含 pet.assistant.* 模块 import），单独报，不混进每档样本。
    cold_panel, _cold_service, _cold_cfg, cold_build_ms, cold_frame_ms = fresh_panel(*sizes[0])
    cold_panel.close()
    _pump_deferred()
    print(f"冷启动首次构建（{sizes[0][0]}x{sizes[0][1]}，含模块 import）: "
          f"build={cold_build_ms:.2f} ms  首帧={cold_frame_ms:.2f} ms")

    build_rows: list[list[str]] = []
    prog_rows: list[list[str]] = []
    drawer_rows: list[list[str]] = []
    scroll_rows: list[list[str]] = []
    width_rows: list[list[str]] = []
    details: dict = {}

    for width, height in sizes:
        label = f"{width}x{height}"
        builds = measure_builds(width, height)
        progression = measure_progression(width, height)
        details[label] = {"build": builds, "progression": progression}

        build_rows.append([
            label,
            f"{builds['build']['median']:.2f}",
            f"{builds['build']['p95']:.2f}",
            f"{builds['build']['min']:.2f}",
            f"{builds['build']['max']:.2f}",
            f"{builds['first_frame']['median']:.2f}",
            " ".join(f"{value:.1f}" for value in builds["build_raw"]),
        ])
        prog_rows.append([
            label,
            f"{progression['apply_empty_ms']:.2f}",
            f"{progression['apply_single_ms']:.2f}",
            f"{progression['apply_long_ms']:.2f}",
            f"{progression['grab_empty_ms']:.2f}",
            f"{progression['grab_single_ms']:.2f}",
            f"{progression['grab_long_ms']:.2f}",
        ])
        drawer_rows.append([
            label,
            f"{progression['settings_open_first_total_ms']:.2f}",
            f"{progression['settings_open_warm_ms']:.2f}",
            f"{progression['settings_back_ms']:.2f}",
            f"{progression['tasklog_open_first_total_ms']:.2f}",
            f"{progression['tasklog_open_warm_ms']:.2f}",
            f"{progression['tasklog_back_ms']:.2f}",
        ])
        scroll_rows.append([
            label,
            str(progression["scroll_steps"]),
            f"{progression['scroll_step']['median']:.2f}",
            f"{progression['scroll_step']['p95']:.2f}",
            f"{progression['scroll_repaint']['median']:.2f}",
            f"{progression['scroll_repaint']['p95']:.2f}",
            str(progression["scroll_paint_event_total"]),
            f"{progression['scroll_from_value']}→{progression['scroll_to_value']}",
        ])
        width_rows.append([
            label,
            str(progression["viewport_w"]),
            "%d (目标 %d)" % (progression["content_column_w"],
                              progression["content_column_target"]),
            " / ".join(str(value) for value in progression["bubble_surfaces"]),
            " / ".join(str(value) for value in progression["bubble_heights"]),
            str(progression["body_h"]),
            str(progression["scroll_max"]),
        ])
        print(f"[{label}] 完成", flush=True)

    table("首次构建 AssistantPanel（ms）",
          ["尺寸", "中位数", "p95", "min", "max", "构建+首帧中位数", "5 次原始值"],
          build_rows)
    table("空态 → 单轮 → 长文：布局与整窗重绘（ms）",
          ["尺寸", "空态布局", "单轮布局", "长文布局", "空态grab", "单轮grab", "长文grab"],
          prog_rows)
    table("整页切换（ms，A1；首次进页含该页内容懒建，back = 返回对话）",
          ["尺寸", "设置首开", "设置热开", "设置返回", "记录首开", "记录热开", "记录返回"],
          drawer_rows)
    table(f"长文滚动（真实 QWheelEvent 向上，{SCROLL_STEPS} 步上限；ms）",
          ["尺寸", "实际步数", "投递中位", "投递p95", "重绘中位", "重绘p95",
           "Paint 事件数", "滚动条 起→止"],
          scroll_rows)
    table("内容列宽度实测（px）",
          ["尺寸", "视口宽", "内容列宽（目标）", "气泡面宽（依次）", "气泡面高（依次）",
           "消息体高", "滚动上限"],
          width_rows)
    gate_rows = []
    for width, height in sizes:
        facts = details[f"{width}x{height}"]["progression"]
        gate_rows.append([
            f"{width}x{height}",
            str(facts["content_column_w"]),
            str(facts["content_column_target"]),
            "/".join(str(v) for v in facts["axis"]),
            str(len(facts["idle_periodic_timers"])),
            "%d→%d" % (len(facts["conversation_active_visual_timers"]),
                       len(facts["aux_active_visual_timers"])),
            str(len(facts["conversation_visual_timers_after_return"])),
            str(facts["layout_floating_calls_during_scroll"]),
            str(facts["layout_floating_calls_on_resize"]),
            str(facts["layout_floating_calls_on_page_round_trip"]),
            f"{facts['widgets_baseline']}→{facts['widgets_after_30_round_trips']}",
        ])
    table("A1 完成门（实测）",
          ["尺寸", "内容列", "列目标", "轴 左/右", "空闲周期timer",
           "视觉timer 对话→辅助页", "返回后视觉timer",
           "滚动重摆", "resize 重摆", "进页往返重摆", "控件数 30 次往返"],
          gate_rows)

    print("\n== 逐档原始明细（json，便于复核） ==")
    import json

    print(json.dumps(details, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
