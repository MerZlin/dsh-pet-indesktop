# -*- coding: utf-8 -*-
"""4.5.0 收口：助手旅程里「自动可验证却没人验证」的那一段。

阶段 C 的「全文检索打开会话并定位命中」此前只被验证了一半：
`tests/test_assistant_search_wiring.py::test_clicking_a_hit_really_opens_that_session`
核对了「会话切过去了、回到对话页」，**没有一个用例核对命中的那条消息真的进了视野**。
`panel._reveal_message` 退化成空实现、或定位算在旧布局上，全套测试仍然全绿。

本文件用真 `AssistantPanel` + 真 Qt 事件循环 + 真 `session_search` 内核跑完整旅程：
搜索框输入 → 结果行 → 点行 → 会话切换 → 那一条消息是否真的在视野里。

实测结论（2026-10-31，本机 offscreen、40 条消息、命中在第 5 条）：**定位落空**——
`open_search_hit` 在会话布局算完之前就调 `ensureWidgetVisible`，滚动值停 406 时
内容高度还是 2928px，布局随后收缩到 2088px，命中的那一格最终停在视口上沿之外
（`y = -76`，视口高约 500+）。布局稳定后再调一次就正常（`y = 24`）。

**已修**（4.5.0 收口 reveal-message 批）：定位不再"调一次算完"，改为跟着滚动条的
真实结算信号 `rangeChanged` 反复重算（`pet/assistant/reveal.py`）。原来这两条是
`xfail(strict=True)`，标记已按约定删掉——它们现在是普通的通过用例。
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import panel as asst_panel  # noqa: E402
from pet.assistant import session as asst_session  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_until  # noqa: E402

app = QApplication.instance() or QApplication([])

#: 命中词只出现在第 `MARK_INDEX` 条消息里：标题与首条用户消息里都没有它。
MARK_WORD = "验收标记词"
MARK_INDEX = 5
TOTAL_MESSAGES = 40


def _pump(ms: int = 60) -> None:
    deadline = time.time() + ms / 1000.0
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _panel(tmp_path):
    cfg = Config(base=tmp_path)
    service = _FakeService()
    panel = asst_panel.AssistantPanel(cfg, service=service)
    return panel, service, cfg


def _seed_long_session(cfg, *, title: str = "长会话") -> str:
    """造一条 40 条消息的会话：只有第 ``MARK_INDEX`` 条含命中词。

    长会话是这条旅程的必要条件——短会话一屏放得下，「定位命中」和「停在底部」
    看起来一模一样，断言就没有证伪力。
    """
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="s")
    session.custom_title = title
    session.messages = [
        ChatMessage(
            "user" if index % 2 == 0 else "assistant",
            (f"这条里只有一句话：{MARK_WORD} 已经落地。" if index == MARK_INDEX
             else f"第 {index} 条填充对话，用来把会话撑到超过一屏。"),
            message_id=f"m{index}",
        )
        for index in range(TOTAL_MESSAGES)
    ]
    store.save(session)
    store.flush()
    return session.session_id


def _in_viewport(panel, bubble) -> bool:
    """这条消息格是否与滚动区可视矩形相交（坐标走 Qt 自己的映射）。"""
    viewport = panel.conversation.viewport()
    if viewport is None or viewport.width() <= 0 or viewport.height() <= 0:
        return False
    top_left = bubble.mapTo(viewport, QPoint(0, 0))
    return viewport.rect().intersects(QRect(top_left, bubble.rect().size()))


def _viewport_offset(panel, bubble) -> QPoint:
    """断言消息里带上实测坐标：定位落空时能直接看出 y=-76 这种"在上沿之外"。"""
    viewport = panel.conversation.viewport()
    if viewport is None:
        return QPoint(-99999, -99999)
    return bubble.mapTo(viewport, QPoint(0, 0))


def test_clicking_a_search_hit_really_reveals_the_matching_message(tmp_path):
    """搜索 → 点结果行 → 会话切换 → 命中的那条真的进了视野（不是停在底部）。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = _seed_long_session(cfg)
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        _pump(120)
        results = panel.search_results()
        assert results is not None

        panel.session_search.setText(MARK_WORD)
        assert _pump_until(lambda: results.row_count() == 1), "正文命中必须出现在结果行里"

        hits = list(getattr(panel.search_report(), "hits", ()) or ())
        assert len(hits) == 1
        assert hits[0].session_id == session_id
        assert hits[0].message_index == MARK_INDEX, (
            f"命中的消息序号应是 {MARK_INDEX}，实际 {hits[0].message_index}"
        )

        assert results.activate_row(0) is True
        assert _pump_until(lambda: panel.current_session_id() == session_id)
        _pump(150)

        bubbles = list(panel._bubbles or ())
        assert len(bubbles) == TOTAL_MESSAGES, f"会话格数应与消息数一致：{len(bubbles)}"
        assert _in_viewport(panel, bubbles[MARK_INDEX]), (
            "命中的那条消息没有进入视野："
            f"目标格 y={_viewport_offset(panel, bubbles[MARK_INDEX]).y()}"
        )
        assert not _in_viewport(panel, bubbles[-1]), (
            "视口仍停在最后一条，说明定位没有真的发生："
            f"末条 y={_viewport_offset(panel, bubbles[-1]).y()}"
        )
    finally:
        panel.close()
        _pump(60)


def test_the_panel_entry_point_moves_the_viewport_off_the_bottom(tmp_path):
    """直接调面板入口时也必须真的滚过去：命中在前部，视口不能仍停在第 40 条。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = _seed_long_session(cfg, title="长会话二")
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        _pump(120)

        assert panel.open_search_hit(session_id, MARK_INDEX) is True
        _pump(150)
        bubbles = list(panel._bubbles or ())
        assert len(bubbles) == TOTAL_MESSAGES
        assert _in_viewport(panel, bubbles[MARK_INDEX]), (
            "入口调用没有把目标滚进视野："
            f"目标格 y={_viewport_offset(panel, bubbles[MARK_INDEX]).y()}"
        )
        assert not _in_viewport(panel, bubbles[-1]), (
            "视口仍停在最后一条，说明定位没有真的发生："
            f"末条 y={_viewport_offset(panel, bubbles[-1]).y()}"
        )
    finally:
        panel.close()
        _pump(60)


def test_an_out_of_range_hit_index_is_clamped_instead_of_raising(tmp_path):
    """越界序号（会话在搜索与点击之间被追加过）不能把面板炸掉。"""
    panel, _service, cfg = _panel(tmp_path)
    try:
        session_id = _seed_long_session(cfg, title="长会话三")
        panel.show()
        panel.open_history()
        panel.refresh_sessions()
        _pump(120)

        assert panel.open_search_hit(session_id, TOTAL_MESSAGES + 50) is True
        _pump(150)
        bubbles = list(panel._bubbles or ())
        assert bubbles, "越界定位之后会话仍必须可用"
        assert _in_viewport(panel, bubbles[-1]), (
            "越界序号应夹到最末一条（停在底部）："
            f"末条 y={_viewport_offset(panel, bubbles[-1]).y()}"
        )
    finally:
        panel.close()
        _pump(60)
