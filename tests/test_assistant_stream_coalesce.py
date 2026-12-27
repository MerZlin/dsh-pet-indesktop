# -*- coding: utf-8 -*-
"""正文流式增量的合并窗口（item1）：一拍一次重排，收口不丢字。

为什么钉这些：正文的一次重排要把**整篇**重新解析一遍（Markdown + `QTextDocument`），
而增量是逐 token 来的——长答案逐帧重排就是 O(n²)（实测 20000 字 / 1000 条增量：
重排 1000 次、占住 GUI 线程 12 秒）。合并窗口是唯一的解药，所以三条性质都得有机器
判据：**拍内合并**、**短正文不合并**、**任何终态都把最后一段补上屏并停表**。

纪律：offscreen；只等真实的 QTimer 到点（`_wait_until` 轮询，不赌固定 sleep 断言）。
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402

from pet.assistant import cards as cards_mod  # noqa: E402
from pet.chat import activity_view  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 一条已经在合并档位之上的长正文（`STREAM_EAGER_CHARS` 的两倍多）。
LONG_TEXT = "这一句话会被反复重排。" * 200


def _bubble() -> cards_mod.AssistantBubble:
    bubble = cards_mod.AssistantBubble(cards_mod.ROLE_ASSISTANT, "")
    bubble.apply_available_width(760)
    return bubble


def _count_renders(bubble) -> list[int]:
    """把 `_render_body` 换成计数版：每次重排记下当时正文的长度。"""
    renders: list[int] = []
    real = bubble._render_body

    def counted() -> None:
        renders.append(len(bubble.text()))
        real()

    bubble._render_body = counted
    return renders


def _wait_until(predicate, budget: float = 2.0) -> bool:
    deadline = time.time() + budget
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_a_long_answer_repaints_once_per_beat_instead_of_once_per_delta():
    """长正文：同一拍里的增量必须攒着，到点只重排**一次**。"""
    bubble = _bubble()
    try:
        bubble.append_text(LONG_TEXT)  # 首条走领先沿：立刻上屏
        renders = _count_renders(bubble)
        for _ in range(20):
            bubble.append_text("增量。")
        assert renders == [], "同一拍内的增量被逐条重排了（等于没合并）"
        assert _wait_until(lambda: renders), "拍子到了却没有重排"
        assert len(renders) == 1, f"一拍只许重排一次（实际 {len(renders)} 次）"
        assert bubble.text().endswith("增量。"), "攒下的增量丢了"
        assert "增量。" in bubble.body.text(), "攒下的增量没上屏"
    finally:
        bubble.deleteLater()


def test_a_short_answer_still_paints_every_delta():
    """短正文不合并：那个量级的重排本身不贵，攒一拍只会把上屏往后推。"""
    bubble = _bubble()
    try:
        renders = _count_renders(bubble)
        for _ in range(5):
            bubble.append_text("一小段。")
        assert len(renders) == 5, f"短正文也该逐条上屏（实际 {len(renders)} 次重排）"
        assert "一小段。" in bubble.body.text()
    finally:
        bubble.deleteLater()


def test_the_legacy_delta_path_goes_through_the_merged_paint(tmp_path):
    """`panel._on_delta`（老引擎）也走同一个合并入口——不是只有 Harness 那条被合并。"""
    from tests.test_assistant_panel import _last_bubble, _panel, _send

    panel, service, _ = _panel(tmp_path)
    try:
        rid = _send(panel, service)
        service.delta.emit(rid, LONG_TEXT)
        app.processEvents()
        bubble = _last_bubble(panel)
        renders = _count_renders(bubble)
        for _ in range(20):
            service.delta.emit(rid, "增量。")
        app.processEvents()
        assert len(renders) <= 1, f"老引擎的增量被逐条重排了（{len(renders)} 次）"
        assert _wait_until(lambda: "增量。" in bubble.body.text()), "拍子到了却没上屏"
    finally:
        panel.deleteLater()


@pytest.mark.parametrize("terminal", ["finish", "fail", "stopped", "inconclusive"])
def test_every_terminal_paints_the_last_delta_and_stops_the_clock(terminal):
    """终态/取消/出错：最后一段必须立刻补上屏，并且定时器必须停。"""
    bubble = _bubble()
    try:
        bubble.append_text(LONG_TEXT)
        bubble.append_text("最后一段。")  # 攒在缓冲里，还没上屏
        assert "最后一段。" not in bubble.body.text()
        if terminal == "finish":
            bubble.finish("")
        elif terminal == "fail":
            bubble.fail("这一轮没做成")
        elif terminal == "inconclusive":
            bubble.inconclusive("没人判过这一轮")
        else:
            bubble.stopped()
        assert "最后一段。" in bubble.body.text(), f"{terminal} 之后最后一段丢了"
        assert bubble._stream_timer.isActive() is False, f"{terminal} 之后还留着定时器"
        assert bubble._stream_pending is False
    finally:
        bubble.deleteLater()


def test_finishing_with_the_authoritative_text_supersedes_the_buffer():
    """`finish(全文)` 用权威正文替代缓冲：不重复、不丢字。"""
    bubble = _bubble()
    try:
        answer = LONG_TEXT + "最后一段。"
        bubble.append_text(LONG_TEXT)
        bubble.append_text("最后一段。")
        bubble.finish(answer)
        assert bubble.text() == answer
        assert bubble.body.text().count("最后一段。") == 1, "缓冲被当成正文又追加了一遍"
        assert bubble._stream_timer.isActive() is False
    finally:
        bubble.deleteLater()


def test_set_content_takes_over_the_buffer():
    """整段替换（恢复 / durable 重建）把攒着的增量作废，并停表。"""
    bubble = _bubble()
    try:
        bubble.append_text(LONG_TEXT)
        bubble.append_text("旧尾巴。")
        bubble.set_content("权威正文。")
        assert "旧尾巴。" not in bubble.body.text()
        assert "权威正文。" in bubble.body.text()
        assert bubble._stream_timer.isActive() is False
    finally:
        bubble.deleteLater()


def test_the_flushed_body_equals_one_full_render():
    """合并只改重排的**时机**，不改上屏内容：冲干净之后与整篇一次渲染逐字节相同。"""
    answer = "".join(f"第 {n} 段：这一句话会被反复重排。\n\n" for n in range(1, 120))
    assert len(answer) > cards_mod.STREAM_EAGER_CHARS
    bubble = _bubble()
    fresh = _bubble()
    try:
        for start in range(0, len(answer), 100):
            bubble.append_text(answer[start:start + 100])
        bubble.finish("")
        fresh.set_content(answer)
        assert bubble.text() == answer, "增量累计与原文不一致"
        assert bubble.body.text() == fresh.body.text(), "合并后上屏的正文与整篇渲染不一致"
    finally:
        bubble.deleteLater()
        fresh.deleteLater()


def test_tool_rows_are_not_queued_behind_the_body_buffer():
    """工具行/步骤**不进**合并窗口：正文攒着的时候它们照样逐帧实时。"""
    bubble = _bubble()
    try:
        bubble.append_text(LONG_TEXT)
        bubble.append_text("攒着不上屏。")
        assert "攒着不上屏。" not in bubble.body.text()
        bubble.add_step("📁 看完目录 下载（42 项）")
        assert "看完目录" in "\n".join(bubble.steps.lines()), "步骤行被正文的合并窗口挡住了"
    finally:
        bubble.deleteLater()


def test_the_stream_beat_is_one_number():
    """正文与思考两条流共用唯一一份节拍常量（两处不许各写一份字面量）。"""
    bubble = _bubble()
    surface = QWidget()
    thinking = activity_view.ThinkingPanel(surface, QVBoxLayout(surface))
    try:
        assert cards_mod.STREAM_TEXT_INTERVAL_MS is activity_view.STREAM_TEXT_INTERVAL_MS
        assert bubble._stream_timer.interval() == activity_view.STREAM_TEXT_INTERVAL_MS
        assert thinking._refresh_timer.interval() == activity_view.STREAM_TEXT_INTERVAL_MS
        assert 60 <= activity_view.STREAM_TEXT_INTERVAL_MS <= 100, "节拍必须落在 60–100ms"
    finally:
        thinking.deleteLater()
        surface.deleteLater()
        bubble.deleteLater()


def test_the_harness_view_path_goes_through_the_merged_paint(tmp_path):
    """`harness_lane.on_view`（新引擎）走同一个合并入口——两条投影路径都得覆盖。"""
    from pet.assistant import harness_lane as lane_mod
    from tests.test_assistant_harness_e_ui_w9 import _lane_panel, _lane_view
    from tests.test_harness_projection import durable, text_message

    panel = _lane_panel(tmp_path)
    try:
        lane = lane_mod.lane_for(panel)
        assert lane is not None, "这条面板拿不到 Harness 接线，用例就测不到 on_view"
        panel._add_bubble(cards_mod.ROLE_ASSISTANT, "")
        bubble = panel._active_bubble()
        assert bubble is not None
        messages = [durable("user_intent", {"submissionId": "submission:s1"}, 1),
                    text_message(2, LONG_TEXT)]
        lane.on_view(_lane_view(lane, messages))
        assert bubble.text() == LONG_TEXT, "第一帧正文没上屏"
        # 三帧投影先全建好（建投影是这次调用的主要耗时），再连发三帧：这样测到的是
        # "同一拍里的增量有没有被合并"，不是"投影算得慢不慢"。3 帧若逐条上屏必是 3 次。
        # 正文必须**逐帧长**（canonical 的 modelText 是整篇、不是增量），否则走的是
        # "durable 重建整段替换"那一支，不是流式追加。
        views = []
        grown = LONG_TEXT
        for extra in ("增量一。", "增量二。", "增量三。"):
            grown += extra
            messages.append(text_message(len(messages) + 1, grown))
            views.append(_lane_view(lane, list(messages)))
        renders = _count_renders(bubble)
        for view in views:
            lane.on_view(view)
        assert len(renders) <= 1, f"Harness 的增量被逐条重排了（{len(renders)} 次）"
        assert _wait_until(lambda: "增量三。" in bubble.body.text()), "拍子到了却没上屏"
    finally:
        panel.deleteLater()
        app.processEvents()
