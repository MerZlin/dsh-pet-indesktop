# -*- coding: utf-8 -*-
"""AUTO-MODEL Task D：**上下文占用小圆环**（最近一次真实装配）。

绑定规范：`D:/dsh-pet-4.5/evidence/45/CONTEXT-RING-OPS55-2026-11-23.md`（下称「规范」）。

本文件钉三件事，各自独立变红：

1. **两笔账不混**（规范 §1）：圆环只说「最近一次装配占了多少窗口」，文案里**不出现**
   「本对话」「缓存」「元」「省」「累计」；用量行只说「这个对话累计烧了多少」，文案里
   **不出现**「窗口」「装配」。两者永不相加、永不互相推算。
2. **五态如实**（规范 §4）：实测 / 估算 / 无数据 / 窗口待补全 / 过载。缺字段一律 `None`
   （未知），**不是 0**；剩余量只有服务端给了才算，不拿 `window - used - reserved` 冒充。
3. **几何与交互**（规范 §3/§7/§8/§10.1/§10.4）：28×28、模型药丸紧左、与三枚药丸同一条带；
   键盘可达、Esc 回焦点、角色只在内存里切换、换会话回主脑。

数字取自规范 §4.1 的示例夹具（示例数字自洽：4120+1880+5240+1105 = 12,345）；过载那一段
规范给的示例数字加起来不等于 141,000（示例而已），本文件用一份**自洽**的过载夹具
（4,120+1,880+5,240+129,760 = 141,000），断言同样逐字。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from pet.assistant import context_ring as ring_mod
from pet.assistant.harness_usage import compact_tokens as usage_compact  # noqa: E402
from pet.assistant import harness_usage as usage_mod  # noqa: E402
from pet.assistant import theme  # noqa: E402


# ---------------------------------------------------------------- 夹具（契约形状）
def _kernel_block(**overrides) -> dict:
    """内核 `contextComposition` 的真实字段名（`crates/pet-types` events 契约）。"""
    block = {
        "estimatorVersion": "pet-context-bytes4-v1",
        "windowTokens": 128000,
        "reservedOutputTokens": 8000,
        "systemPromptTokens": 4120,
        "toolSchemaTokens": 1880,
        "toolSchemaBasis": "attached",
        "protocolOverheadTokens": 0,
        "prefixTokens": 5240,
        "dynamicTailTokens": 1105,
        "extraTokens": 0,
        "estimatedInputTokens": 12345,
        "measured": {"inputTokens": 12345},
    }
    block.update(overrides)
    return block


def _planned_block(**overrides) -> dict:
    """规范 §2.2 那一组计划别名（window/system/tools/…），与上者等价。"""
    block = {
        "window": 128000,
        "system": 4120,
        "tools": 1880,
        "history": 5240,
        "tail": 1105,
        "reserved": 8000,
        "remaining": 107655,
        "estimated": False,
    }
    block.update(overrides)
    return block


def _composition(**overrides) -> "ring_mod.ContextComposition":
    composition = ring_mod.from_usage_block(_kernel_block(**overrides))
    assert composition is not None, "夹具没有归一化出组成（映射坏了）"
    return composition


def _no_receipt_block(**overrides) -> dict:
    """同一份内核形状，但**没有回执**（`measured` 键不出现）的原始块。"""
    block = _kernel_block(**overrides)
    block.pop("measured", None)
    return block


def _no_receipt(**overrides) -> "ring_mod.ContextComposition":
    """同一份内核形状，但**没有回执**（`measured` 键不出现）——估算态。

    真实内核里"没报文"的行就是这个形状（`measured: null`）：`used` 只能按四段求和，
    于是并账段缺一侧时它是下界。带回执的同一份装配则是精确读数（见 §12 的用例）。
    """
    block = _kernel_block(**overrides)
    block.pop("measured", None)
    composition = ring_mod.from_usage_block(block)
    assert composition is not None
    return composition


MEASURED_TEXT = "\n".join((
    "本次请求的上下文 · 主脑 · 总量实测",
    "已用 12k / 128k · 9.6%",
    "系统 4.1k · 工具 1.9k",
    "历史 5.2k · 动态尾 1.1k",
    "预留输出 8k · 剩余 108k",
    "分项估算",
))

ESTIMATED_TEXT = "\n".join((
    "本次请求的上下文 · 主脑 · 估算",
    "约 12k / 128k · 9.6%",
    "系统 4.1k · 工具 1.9k",
    "历史 5.2k · 动态尾 1.1k",
    "预留输出 8k · 剩余 108k",
    "估算 · 还没发出去的输入不算",
))

NO_DATA_TEXT = "\n".join((
    "本次请求的上下文 · 还没有读数",
    # 2026-11-26：`no_data` 有两种成因（真没跑过 / 跑过但这拍读不到），
    # 归因只许写推得出来的那一句——原文案只认第一种，与同屏角色行的「读不到」打脸。
    "这个会话没有可用的装配读数",
    "下一次提问之后这里会显示占用",
))

PENDING_TEXT = "\n".join((
    "本次请求的上下文 · 主脑 · 窗口未知",
    "已用 12k（还算不出比例）",
    "窗口大小没读到：补齐一次之后这里会显示比例",
))

OVERFLOW_TEXT = "\n".join((
    "本次请求的上下文 · 主脑",
    "已用 141k / 128k · 110%",
    "超过窗口：按实情显示，不做截断",
    "系统 4.1k · 工具 1.9k",
    "历史 5.2k · 动态尾 130k",
    "预留输出 8k · 剩余 未知",
))


def _measured(**overrides) -> "ring_mod.ContextComposition":
    return _composition(**{"remainingTokens": 107655, **overrides})


def _estimated() -> "ring_mod.ContextComposition":
    return _composition(estimatorVersion="v2", measured=None, remainingTokens=107655)


def _overflow() -> "ring_mod.ContextComposition":
    """过载夹具：**没有回执**（估算态），四段之和 141,000 对着 128,000 的窗口。

    带回执时"已用"取回执值，改四段并不会让这个数变大——真实超窗要靠回执比窗口大
    （见 §12 的 `test_a_provider_report_is_the_used_number_when_it_arrives`）。
    """
    return _no_receipt(dynamicTailTokens=129760)


FACTORIES = (_measured, _estimated, _overflow,
             lambda: _composition(windowTokens=None), lambda: None)


# ================================================================ 1. 归一化（唯一入口）
def test_the_kernel_field_names_and_the_plan_aliases_normalise_to_the_same_thing():
    """真实内核字段与计划别名，映射之后是**同一份**组成（映射只有一处）。"""
    kernel = ring_mod.from_usage_block(_kernel_block())
    planned = ring_mod.from_usage_block(_planned_block())
    assert kernel is not None and planned is not None
    assert (kernel.window, kernel.system, kernel.tools, kernel.history, kernel.tail,
            kernel.reserved) == (128000, 4120, 1880, 5240, 1105, 8000)
    assert (planned.window, planned.system, planned.tools, planned.history, planned.tail,
            planned.reserved) == (128000, 4120, 1880, 5240, 1105, 8000)
    assert kernel.used() == 12345, "已用 = 系统 + 工具 + 历史 + 动态尾（信封为 0 时）"
    assert planned.used() == kernel.used()


def test_the_overhead_and_extra_segments_are_not_dropped():
    """`protocolOverheadTokens` / `extraTokens` 是内核真发的数：不能悄悄丢。"""
    composition = ring_mod.from_usage_block(_no_receipt_block(
        protocolOverheadTokens=48, extraTokens=3000, estimatedInputTokens=15393))
    assert composition is not None
    assert composition.used() == 15393, (
        "稳定前缀的信封与图片/提示补收都要进已用，否则比内核声明的估算总数偏少")
    assert composition.history == 5240 + 48
    assert composition.tail == 1105 + 3000


def test_a_missing_field_is_unknown_and_a_zero_is_a_real_reading():
    """缺字段 = None（未知）；0 是一次真实读数。两者绝不混。"""
    composition = ring_mod.from_usage_block(_kernel_block(
        systemPromptTokens=0, toolSchemaTokens=None, measured=None))
    assert composition is not None
    assert composition.system == 0, "0 是「这一段真的是 0」，不是未知"
    assert composition.tools is None, "没报就是没报，不许写 0"
    assert composition.used_partial() is True
    assert composition.used() == 0 + 5240 + 1105


def test_the_used_total_never_includes_the_reserved_output():
    """预留输出是「给答案留的房间」，不是已占用的输入。"""
    composition = _composition()
    assert composition.used() == 12345
    assert composition.reserved == 8000


def test_a_block_without_any_composition_is_not_a_composition():
    assert ring_mod.from_usage_block(None) is None
    assert ring_mod.from_usage_block({}) is None
    assert ring_mod.from_usage_block({"requestId": "req-1", "inputTokens": 10}) is None


def test_a_measured_receipt_supersedes_the_estimate_without_moving_the_split():
    """实测到达 ⇒ 估算降到实测（同一份拆项，不改数字、不写盘、不需刷新）。"""
    estimated = ring_mod.from_usage_block(_kernel_block(measured=None))
    measured = ring_mod.from_usage_block(_kernel_block(measured={"inputTokens": 12345}))
    assert estimated is not None and measured is not None
    assert estimated.estimated is True and measured.estimated is False
    assert (estimated.system, estimated.tools, estimated.history, estimated.tail) == (
        measured.system, measured.tools, measured.history, measured.tail)


def test_the_request_kind_travels_with_the_composition_for_the_detail():
    composition = ring_mod.composition_in({
        "requests": [{"requestKind": "planner", "contextComposition": _kernel_block()}]})
    assert composition is not None and composition.request_kind == "planner"


def test_the_latest_assembly_is_the_newest_turn_and_the_last_composed_row_in_it():
    """取「最后一个已折叠回合里最后一个带组成块的请求行」；同回合回退窗口 ≤ 8 行。"""
    older = {"requests": [{"requestKind": "answer",
                           "contextComposition": _kernel_block(windowTokens=64000)}]}
    newest_rows = ([{"requestKind": "answer"}] * 3
                   + [{"requestKind": "planner",
                       "contextComposition": _kernel_block(windowTokens=128000)}]
                   + [{"requestKind": "answer"}])
    turns = [("turn:a", older), ("turn:b", {"requests": newest_rows})]
    composition = ring_mod.latest_assembly(turns)
    assert composition is not None and composition.window == 128000
    assert composition.request_kind == "planner"
    assert ring_mod.latest_assembly([]) is None
    assert ring_mod.latest_assembly([("turn:a", {"requests": [{"requestKind": "answer"}]})]) is None


def test_a_composition_beyond_the_fallback_window_is_not_read():
    """回退窗口是有界的（≤ 8 行）：更早的组成不当成「最近一次」。"""
    rows = [{"contextComposition": _kernel_block()}] + [{"requestKind": "answer"}] * 9
    assert ring_mod.latest_assembly([("turn:a", {"requests": rows})]) is None


# ================================================================ 2. 五态与文案（§4.1 逐字）
def test_a_measured_assembly_states_the_five_lines_verbatim():
    composition = _measured()
    assert ring_mod.ring_state(composition) == "measured"
    assert "\n".join(ring_mod.tooltip_lines(composition)) == MEASURED_TEXT
    # 悬停只有一行百分比（用户裁定）：明细在点击之后，不在悬停里铺开
    assert ring_mod.hover_text(composition) == (
        "本次请求的上下文 · 9.6% · 点开看明细")


def test_an_estimated_assembly_is_dashed_grey_and_says_about_and_its_version(caplog):
    assert ring_mod.ring_state(_estimated()) == "estimated"
    assert "\n".join(ring_mod.tooltip_lines(_estimated())) == ESTIMATED_TEXT
    assert ring_mod.hover_text(_estimated()) == (
        "本次请求的上下文 · 约 9.6% · 点开看明细")
    # 口径版本号是内部标识（用户裁定）：屏上任何一处都不写，只进诊断日志
    composition = _estimated()
    assert composition.estimator_version == "v2"
    assert composition.estimator_version not in ring_mod.sheet_text(composition)
    ring = _widget()
    with caplog.at_level("INFO", logger="pet.assistant.context_ring"):
        ring.set_composition(composition)
        ring.set_composition(composition)     # 同一版再刷一次：不重复记
    notes = [record.getMessage() for record in caplog.records
             if "估算口径" in record.getMessage()]
    assert len(notes) == 1, notes
    assert composition.estimator_version in notes[0], notes


def test_an_estimate_without_a_version_still_names_the_measure_it_cannot_take():
    composition = _composition(estimatorVersion=None, measured=None, remainingTokens=107655)
    assert ring_mod.ring_state(composition) == "estimated"
    assert ring_mod.tooltip_lines(composition)[-1] == "估算 · 还没发出去的输入不算"


def test_no_composition_is_no_data_and_draws_no_arc():
    assert ring_mod.ring_state(None) == "no_data"
    assert "\n".join(ring_mod.tooltip_lines(None)) == NO_DATA_TEXT
    # 没有读数就没有悬停提示：那一档整枚环是收起的（不留一个读起来像失败的空圈）
    assert ring_mod.hover_text(None) == ""


def test_a_missing_window_states_the_used_number_and_a_completion_path():
    composition = _composition(windowTokens=None)
    assert ring_mod.ring_state(composition) == "window_pending"
    assert "\n".join(ring_mod.tooltip_lines(composition)) == PENDING_TEXT
    # 算不出比例就不写百分比，也不猜一个分母
    hover = ring_mod.hover_text(composition)
    assert hover == "本次请求的上下文 · 已用 12k（还算不出比例） · 点开看明细", hover
    assert "%" not in hover


def test_an_overfull_assembly_is_stated_not_clamped():
    composition = _overflow()
    assert ring_mod.ring_state(composition) == "overflow"
    assert composition.used() == 141000
    assert "\n".join(ring_mod.tooltip_lines(composition)) == OVERFLOW_TEXT
    assert ring_mod.percent_text(composition.used() / composition.window) == "110%"
    assert ring_mod.hover_text(composition) == (
        "本次请求的上下文 · 110%（超过窗口） · 点开看明细")


def test_a_missing_segment_makes_the_number_a_lower_bound():
    composition = _no_receipt(toolSchemaTokens=None, remainingTokens=107655)
    lines = ring_mod.tooltip_lines(composition)
    assert composition.used() == 10465, "缺一段时不许多算，也不许算成 0"
    assert lines[1] == "已用 至少 10k / 128k · 8.2%", lines
    assert "工具 未报" in "\n".join(lines), "缺报的段写「未报」，不许写 0"


def test_a_missing_remaining_is_unknown_and_never_window_minus_used():
    composition = _composition()          # 内核今天不给剩余
    lines = ring_mod.tooltip_lines(composition)
    assert lines[4] == "预留输出 8k · 剩余 未知", lines
    text = "\n".join(lines)
    assert "107,655" not in text and "112,000" not in text, (
        "剩余缺报时不许拿 window - used 或 window - used - reserved 冒充")
    sheet = ring_mod.sheet_text(composition)
    assert "剩余：模型服务没回报，不按窗口倒推" in sheet, sheet


# ================================================================ 3. 两笔账、文字纪律
@pytest.mark.parametrize("factory", FACTORIES)
def test_no_state_mentions_money_or_the_conversation_total(factory):
    text = "\n".join(ring_mod.tooltip_lines(factory()))
    for word in ("本对话", "缓存", "$", "元", "省", "累计"):
        assert word not in text, (word, text)


@pytest.mark.parametrize("factory", FACTORIES)
def test_no_state_uses_a_question_mark_or_a_character_glyph(factory):
    text = "\n".join(ring_mod.tooltip_lines(factory()))
    assert "?" not in text and "？" not in text, text
    for glyph in ("◌", "…", "▸", "▾", "●", "○", "--", "∞"):
        assert glyph not in text, (glyph, text)


def test_the_percentage_rules_are_one_scale():
    """≥10 取整；<10 一位小数；>0 且不足 0.05% 写「不足 1%」；0 才是 0%。"""
    assert ring_mod.percent_text(0.0) == "0%"
    assert ring_mod.percent_text(0.0964) == "9.6%"
    assert ring_mod.percent_text(0.10) == "10%"
    assert ring_mod.percent_text(1.10) == "110%"
    assert ring_mod.percent_text(0.0001) == "不足 1%"
    assert ring_mod.percent_text(None) == ""


def test_the_compact_ruler_matches_the_usage_line_scale():
    assert ring_mod.thousands_text(12345) == "12,345"
    # 紧凑尺：屏上那一行用 12k / 128k（准确值在详情里）
    assert usage_compact(12345) == "12k" and usage_compact(128000) == "128k"
    line = usage_mod.conversation_line(
        totals=usage_mod.TurnTotals(requests=1, input=12345, output=0), turns=1)
    assert line.startswith("本对话 12k tokens"), line


# ================================================================ 4. 可访问名（§7）
def test_the_accessible_name_carries_the_reading_or_the_honest_absence():
    assert ring_mod.accessible_name(_composition()) == (
        "上下文占用 9.6%（已用 12k / 128k · 总量实测）")
    assert ring_mod.accessible_name(None) == "上下文占用：还没有读数"
    assert ring_mod.accessible_name(_composition(windowTokens=None)) == (
        "上下文占用：窗口未知，已用 12k")
    assert ring_mod.accessible_name(_overflow()) == (
        "上下文占用 110%（已用 141k / 128k）")
    for factory in (lambda: None, lambda: _composition(windowTokens=None)):
        name = ring_mod.accessible_name(factory())
        assert "%" not in name and "?" not in name, name


# ================================================================ 5. 弧的颜色与线型（§4）
def test_each_state_paints_the_arc_the_way_the_spec_says():
    """弧恒实线；估算的线型差异在**轨道**上（视觉复核第一项）。"""
    assert (ring_mod.arc_color(_composition()), ring_mod.arc_dashed(_composition())) == (
        theme.WATER, False)
    assert (ring_mod.arc_color(_estimated()), ring_mod.arc_dashed(_estimated())) == (
        theme.INK_3, False)
    assert (ring_mod.track_dashed(_estimated()), ring_mod.track_color(_estimated())) == (
        True, theme.LINE)
    assert ring_mod.arc_color(None) == "" and ring_mod.arc_dashed(None) is False
    assert (ring_mod.track_color(_composition(windowTokens=None)),
            ring_mod.track_dashed(_composition(windowTokens=None))) == (theme.LINE_STRONG, True)
    assert (ring_mod.track_color(None), ring_mod.track_dashed(None)) == (theme.LINE, False)


def test_the_arc_fraction_is_the_share_of_the_window_and_never_over_one():
    assert ring_mod.arc_fraction(_composition()) == pytest.approx(12345 / 128000)
    assert ring_mod.arc_fraction(_overflow()) == 1.0
    assert ring_mod.arc_fraction(_composition(windowTokens=None)) is None
    assert ring_mod.arc_fraction(None) is None


def test_overflow_is_a_warning_not_a_failure():
    """过载用既有 WARN（需要注意），不是 FAIL_*（真失败）。"""
    assert ring_mod.overflow_marker(_overflow()) is True
    assert ring_mod.overflow_marker(_composition()) is False
    assert ring_mod.MARKER_COLOR == theme.WARN


# ================================================================ 6. 控件读数（§10.2）
from PySide6.QtCore import QPoint, QPropertyAnimation, QTimer, Qt  # noqa: E402
from PySide6.QtGui import QFontMetrics  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (QApplication, QLabel, QMenu,  # noqa: E402
                               QPushButton, QWidget)

app = QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _no_heavy_warm(monkeypatch):
    """本文件不需要"启动第二刀"（后台 import/字形预热线程）：钉成 no-op。

    取证介质的原因：本机单进程跑整文件时，那条预热线程里的 import 与 GUI 线程的 GC
    交错会偶发 Windows access violation（AGENTS.md 已登记的形态，崩点漂移）；圆环与
    预热毫无关系，那一刀自己的守卫在 `tests/test_assistant_startup2.py`。
    """
    from pet.assistant import heavy_imports

    monkeypatch.setattr(heavy_imports, "warm", lambda *_args, **_kwargs: None)


def _widget() -> "ring_mod.ContextRingButton":
    ring = ring_mod.ContextRingButton()
    ring.resize(ring.size())
    return ring


def test_the_widget_reads_the_same_five_states_as_the_pure_functions():
    ring = _widget()
    ring.set_composition(_measured())
    assert (ring.state(), ring.window(), ring.used(), ring.used_partial()) == (
        "measured", 128000, 12345, False)
    assert ring.fraction() == pytest.approx(12345 / 128000)
    assert (ring.arc_color(), ring.arc_dashed(), ring.overflow_marker()) == (
        theme.WATER, False, False)
    assert not ring.isHidden(), "有读数时环必须在场"
    ring.set_composition(_estimated())
    assert (ring.state(), ring.arc_color(), ring.arc_dashed()) == (
        "estimated", theme.INK_3, False)
    assert ring.track_dashed() is True, "估算的虚线在轨道上"
    ring.set_composition(None)
    assert (ring.state(), ring.fraction(), ring.arc_color()) == ("no_data", None, "")
    # 无数据整枚收起（用户裁定）：顶栏不留一枚既没字也没标签的空心灰环
    assert ring.isHidden(), "无读数时环必须收起"
    assert ring.toolTip() == "", "收起的环不该还有悬停提示"
    ring.set_composition(_composition(windowTokens=None))
    assert (ring.state(), ring.fraction(), ring.track_color(), ring.track_dashed()) == (
        "window_pending", None, theme.LINE_STRONG, True)
    # 窗口未知仍是**有读数**（已用是真实数字）：环留着，只是画不出比例
    assert not ring.isHidden(), "读不到窗口不是没有读数"
    ring.set_composition(_overflow())
    assert (ring.state(), ring.fraction(), ring.overflow_marker()) == ("overflow", 1.0, True)
    assert not ring.isHidden()


def test_the_ring_is_a_28px_square_on_the_badge_band_and_never_grows():
    ring = _widget()
    assert ring.size().width() == 28 and ring.size().height() == 28
    assert ring.height() == theme.BADGE_HEIGHT
    assert ring.sizeHint().width() == 28
    assert ring.objectName() == "assistantContextRing"


def test_the_ring_paints_no_text_of_its_own():
    """L0 只有环：没有文字、没有数字、没有徽标（数值全在悬停与明细里）。"""
    ring = _widget()
    ring.set_composition(_measured())
    assert ring.findChildren(QLabel) == []


def test_the_ring_has_no_timer_and_no_animation():
    """零动效：没有定时器、没有属性动画（系统的「减少动画」开关与它无关）。"""
    ring = _widget()
    ring.set_composition(_measured())
    assert ring.findChildren(QTimer) == []
    assert ring.findChildren(QPropertyAnimation) == []


def test_the_tooltip_stays_bounded_in_lines_and_width():
    """悬停一行（只回答百分比）、明细「≤6 行事实 + ≤1 行脚注」：两样都要窄得能读。

    2026-11-26：上界从 6 放到 7。明细现在与浮层**同源**（`sheet_text` = `tooltip_lines`
    + 脚注），而浮层在过载/估算态本来就多一行脚注——原来只读 `tooltip_lines` 的那一路
    少了它，读屏和屏幕对不上。行数上界仍是硬的：事实 ≤6、脚注 ≤1。
    """
    for factory in FACTORIES:
        ring = _widget()
        ring.set_composition(factory())
        metrics = QFontMetrics(ring.font())
        hover = ring.toolTip()
        if ring.state() == "no_data":
            assert hover == "", "无数据时环是收起的，没有悬停提示"
        else:
            assert hover and "\n" not in hover, hover
            assert metrics.horizontalAdvance(hover) <= 420, hover
            assert ring.detail_text(), "有读数就一定有一份明细"
        lines = ring.detail_text().split("\n")
        assert len(lines) <= 7, (len(lines), lines)
        assert max(metrics.horizontalAdvance(line) for line in lines) <= 420, lines


def test_the_accessible_name_and_description_follow_the_state():
    ring = _widget()
    ring.set_composition(_measured())
    assert "%" in ring.accessibleName()
    # 读屏描述 = 明细那几块（悬停只有百分比，描述仍是完整的）
    assert ring.accessibleDescription() == ring.detail_text()
    assert "%" in ring.accessibleDescription()
    ring.set_composition(None)
    assert "%" not in ring.accessibleName() and "?" not in ring.accessibleName()
    assert ring.accessibleDescription() == ring.detail_text() == NO_DATA_TEXT


# ================================================================ 7. 真面板：挂载与几何（§10.1）
class _FixtureClient:
    """只实现圆环要读的四个只读口（主脑事件 + 角色投影/用量）。不联网、不起线程。"""

    profile_id = "profile:ring"
    backend_id = "backend:ring"

    def __init__(self, parent_events=(), children=(), child_events=None):
        self._parent = list(parent_events)
        self._children = list(children)
        self._child_events = dict(child_events or {})
        self.calls = []

    def projection(self, identity):
        key = str(getattr(identity, "session_id", ""))
        if key.startswith("session:parent"):
            return SimpleNamespace(events=tuple(self._parent))
        return SimpleNamespace(events=tuple(self._child_events.get(key, ())))

    def list_tasks(self, identity, *, turn_id=""):
        self.calls.append(("task.list", turn_id))
        return SimpleNamespace(children=tuple(self._children))

    def read_child(self, identity, task_id, *, turn_id=""):
        self.calls.append(("task.read", task_id))
        suffix = task_id.rsplit(":", 1)[-1]
        return SimpleNamespace(child_identity=(f"session:child{suffix}", f"branch:child{suffix}"))

    def usage(self, identity, *, turn_id=None, limit_rows=64):
        self.calls.append(("usage.query", identity.session_id))
        raise RuntimeError("没有终态")


def _terminal(turn_id: str, sequence: int, compositions=()):
    rows = []
    for index, composition in enumerate(compositions):
        row = {"requestId": f"req-{index}", "inputTokens": 12345, "outputTokens": 100,
               "usageSource": "provider_reported"}
        if composition is not None:
            row["contextComposition"] = composition
            row["requestKind"] = "answer"
        rows.append(row)
    return SimpleNamespace(
        category="turn_terminal", identity=SimpleNamespace(turn_id=turn_id),
        sequence=sequence,
        payload={"terminalState": "completed",
                 "usage": {"requests": rows, "usageComplete": True}})


def _child(task_id: str, role: str, phase: str = "settled"):
    return SimpleNamespace(task_id=task_id, phase=phase, role_name=role,
                           execution_model_id="model:child")


def _wire(panel, client, monkeypatch, session="session:parent:one"):
    """把 `conversation_usage` 的取数换成夹具客户端（**不往真面板上挂假 lane**）。

    真面板 + 假 `_harness_lane` + `close()` 是本机既有的段错误形态（与本批无关，见
    `tests/test_assistant_conversation_usage.py` 的两条既有做法：真面板替换 `refresh`，
    或者假面板跑真 `snapshot`）。这里选第二种的等价形态：只替换取数入口
    `_client_and_identity`，面板本身仍是真面板，关窗路径一行没变。
    """
    from pet.assistant import conversation_usage as conv

    conv.reset_cache()
    identity = SimpleNamespace(profile_id=client.profile_id, backend_id=client.backend_id,
                              session_id=session, branch_id="branch:main")
    monkeypatch.setattr(conv, "_client_and_identity",
                        lambda _panel: (client, identity, session))
    monkeypatch.setattr(conv, "engine_is_harness", lambda _panel: True)
    # 引擎会话 id：分支真源（`message_recall.current_branch`）要靠它才问得出来
    monkeypatch.setattr(ring_mod, "_engine_session", lambda _panel: session)
    return {"session": session}


def _pump(n: int = 4) -> None:
    for _ in range(n):
        app.processEvents()


def _close(panel) -> None:
    """收掉一张面板（`deleteLater` 之后把排队事件推到底，否则 Qt 对象会在一跑里堆积）。"""
    from tests.test_assistant_panel import _pump_deferred

    panel.close()
    panel.deleteLater()
    _pump_deferred()
    _pump()

def _shown(tmp_path, width=1440, height=900):
    from tests.test_assistant_panel import _panel, _pump_deferred

    panel, service, config = _panel(tmp_path)
    panel.resize(width, height)
    panel.show()
    _pump()
    _pump_deferred()
    return panel, service, config


def test_the_model_switcher_mounts_the_ring_and_mounting_twice_is_a_no_op(tmp_path):
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        assert isinstance(ring, ring_mod.ContextRingButton)
        assert ring.parentWidget() is panel.header
        assert ring_mod.mount(panel, panel.header) is ring, "重复挂载长出了第二枚环"
        assert len(panel.header.findChildren(ring_mod.ContextRingButton)) == 1
    finally:
        _close(panel)


def test_the_ring_sits_in_the_model_band_immediately_left_of_the_model_pill(tmp_path):
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        # 无读数时环是收起的（用户裁定），几何只在有读数时才存在
        ring.set_composition(_measured(remainingTokens=107655))
        _pump()
        assert ring.isVisible(), "有读数之后环没有回到顶栏"
        assert ring.size().width() == 28 and ring.height() == theme.BADGE_HEIGHT
        assert ring.y() == panel.status_label.y(), "环与模型药丸不在同一条带上"
        gap = panel.status_label.x() - (ring.x() + ring.width())
        assert gap == panel._header_row.spacing() == 10, gap
        assert panel.workspace_button.x() + panel.workspace_button.width() < ring.x()
        # 环在模型药丸紧左、态标/权限徽标在它右侧（收起的那几枚不计，它们没有几何）
        band = [ring, panel.status_label] + [w for w in (panel.plan_badge_button,
                                                        panel.exec_trust_badge)
                                             if w.isVisible()]
        xs = [widget.x() for widget in band]
        assert xs == sorted(xs) and len(set(xs)) == len(xs), xs
        assert panel.status_label.width() == 200, "环不许抢模型药丸的宽"
    finally:
        _close(panel)


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (940, 680), (860, 580)])
def test_the_ring_never_gets_squeezed_and_the_top_bar_never_overlaps(
        tmp_path, width, height):
    panel, _service, _config = _shown(tmp_path, width, height)
    try:
        panel._header_title_text = "一条足够长的会话名字用来证明标题会先让位"
        panel._elide_header_title()
        # 环在没有读数时是收起的：这条要证的正是"在场时不被挤掉"，先摆一份读数
        panel.context_ring.set_composition(_measured(remainingTokens=107655))
        _pump()
        cluster = [w for w in panel.header.findChildren(QWidget) if w.isVisible()
                   and w.objectName() in {
                       "assistant-workspace", "assistant-status", "assistantExecTrustBadge",
                       "assistantContextRing", "assistant-shell-min", "assistant-shell-close"}]
        assert cluster, "顶栏一枚控件都没找到"
        rects = sorted((w.rect().translated(w.mapTo(panel, QPoint())) for w in cluster),
                       key=lambda r: r.left())
        for left, right in zip(rects, rects[1:]):
            assert left.right() < right.left(), ("顶栏控件重叠", left.getRect(), right.getRect())
        assert all(r.left() >= 0 and r.right() <= panel.width() for r in rects), (
            width, [r.getRect() for r in rects])
        ring = panel.context_ring
        assert ring.isVisible() and ring.width() == 28, "窄窗里环被挤掉了"
        # 标题让位：860 档细头**内容宽度只有 634px**（侧栏占掉其余），环那 38px（28+10）
        # 只能从标题格来出——本树实测 66 → 28；940/1440 两档仍在 60 以上。
        floor = 28 if width == 860 else 60
        assert panel.title_label.width() >= floor, (width, panel.title_label.width())
    finally:
        _close(panel)


def test_the_sheet_is_268_wide_anchored_right_and_inside_the_window(tmp_path):
    panel, _service, _config = _shown(tmp_path, 940, 680)
    try:
        ring = panel.context_ring
        ring.set_composition(_measured(remainingTokens=107655))
        sheet = ring.open_sheet()
        _pump()
        try:
            assert isinstance(sheet, QMenu)
            assert sheet.objectName() == "assistant-context-sheet"
            assert sheet.accessibleName() == "上下文占用明细"
            assert sheet.width() == 268, sheet.width()
            assert sheet.width() <= panel.width() - 48
            offset = sheet.x() - panel.mapToGlobal(QPoint()).x()
            assert 24 <= offset <= panel.width() - 24 - sheet.width(), offset
            assert sheet.y() == ring.mapToGlobal(QPoint(0, ring.height())).y() + 6
            pill_right = panel.status_label.mapToGlobal(
                QPoint(panel.status_label.width(), 0)).x()
            assert sheet.x() + sheet.width() == pill_right, "浮层右缘没对齐模型药丸右缘"
        finally:
            sheet.close()
    finally:
        _close(panel)


def _sheet_labels(sheet) -> str:
    return "\n".join(label.text() for label in sheet.findChildren(QLabel) if label.text())


def test_the_sheet_carries_no_button_and_no_tab_stop(tmp_path):
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        ring.set_composition(_measured(remainingTokens=107655))
        sheet = ring.open_sheet()
        _pump()
        try:
            assert sheet.findChildren(QPushButton) == [], "浮层里不许有按钮"
            for label in sheet.findChildren(QLabel):
                assert label.focusPolicy() == Qt.FocusPolicy.NoFocus, label.text()
        finally:
            sheet.close()
    finally:
        _close(panel)


def test_the_sheet_says_the_same_thing_the_reading_does(tmp_path):
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        ring.set_composition(_measured(remainingTokens=107655))
        sheet = ring.open_sheet()
        _pump()
        try:
            text = _sheet_labels(sheet)
            for expected in ("本次请求的上下文", "9.6%", "已用 12k / 128k", "总量实测",
                             "分项估算", "系统", "4.1k", "工具", "1.9k", "历史", "5.2k",
                             "动态尾", "1.1k", "预留输出", "8k", "剩余", "108k"):
                assert expected in text, (expected, text)
            assert "?" not in text and "本对话" not in text and "缓存" not in text, text
        finally:
            sheet.close()
        ring.set_composition(_composition())        # 剩余缺报
        sheet = ring.open_sheet()
        _pump()
        try:
            text = _sheet_labels(sheet)
            assert "剩余：模型服务没回报，不按窗口倒推" in text, text
            assert "未知" in text, text
            assert "107,655" not in text and "112,000" not in text, text
        finally:
            sheet.close()
    finally:
        _close(panel)


# ================================================================ 8. 键盘与角色（§7/§10.4）
def test_the_keyboard_chain_lands_between_the_workspace_and_the_model(tmp_path):
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        assert ring.focusPolicy() == Qt.FocusPolicy.StrongFocus
        assert panel.workspace_button.nextInFocusChain() is ring
        assert ring.nextInFocusChain() is panel.status_label
    finally:
        _close(panel)


def test_space_opens_the_sheet_and_escape_gives_the_focus_back(tmp_path):
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        ring.set_composition(_measured(remainingTokens=107655))
        ring.setFocus()
        _pump()
        QTest.keyClick(ring, Qt.Key.Key_Space)
        _pump()
        sheet = ring.opened_sheet()
        assert sheet is not None and sheet.isVisible(), "Space 没有打开明细"
        QTest.keyClick(sheet, Qt.Key.Key_Escape)
        _pump()
        assert not sheet.isVisible(), "Esc 没有关掉明细"
        assert ring.hasFocus(), "Esc 之后焦点没有回到环"
        ring.setFocus()
        QTest.keyClick(ring, Qt.Key.Key_Return)
        _pump()
        again = ring.opened_sheet()
        assert again is not None and again.isVisible(), "Enter 没有打开明细（键盘不给打折）"
        again.close()
    finally:
        _close(panel)


def test_the_role_rows_are_main_plus_every_role_this_session_really_ran(tmp_path, monkeypatch):
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(
        parent_events=parent,
        children=[_child("task:1", "力工"), _child("task:2", "审核")],
        child_events={"session:child1": [
            _terminal("turn:c1", 1, [_kernel_block(windowTokens=64000, measured=None)])]})
    panel, _service, _config = _shown(tmp_path, 940, 680)
    try:
        _wire(panel, client, monkeypatch)
        panel.refresh_usage()
        _pump()
        ring = panel.context_ring
        assert ring.state() == "measured"
        assert "本对话" in panel.usage_label.text()
        texts = [text for _key, text in ring.role_rows()]
        assert len(texts) == 3, texts
        assert texts[0].startswith("主脑"), texts
        assert texts[1].startswith("力工") and "64k" in texts[1], texts
        assert texts[2].startswith("审核") and "读不到" in texts[2], texts
    finally:
        _close(panel)


def test_down_and_enter_switch_the_ring_to_that_role(tmp_path, monkeypatch):
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(
        parent_events=parent, children=[_child("task:1", "力工")],
        child_events={"session:child1": [
            _terminal("turn:c1", 1, [_kernel_block(windowTokens=64000, measured=None)])]})
    panel, _service, _config = _shown(tmp_path)
    try:
        _wire(panel, client, monkeypatch)
        panel.refresh_usage()
        _pump()
        ring = panel.context_ring
        assert ring.role_key() == "main"
        sheet = ring.open_sheet()
        _pump()
        try:
            QTest.keyClick(sheet, Qt.Key.Key_Down)
            QTest.keyClick(sheet, Qt.Key.Key_Return)
            _pump()
        finally:
            sheet.close()
        assert ring.role_key() == "力工", ring.role_key()
        assert ring.detail_text().split("\n")[0].startswith("本次请求的上下文 · 力工"), ring.detail_text()
        assert ring.state() == "estimated", ring.state()
        ring.select_role("main")
        assert ring.detail_text().split("\n")[0].startswith("本次请求的上下文 · 主脑")
        # 悬停那一行只说百分比（明细在点击之后）
        assert "%" in ring.toolTip() and "\n" not in ring.toolTip(), ring.toolTip()
    finally:
        _close(panel)


def test_a_selected_role_that_has_no_reading_keeps_naming_itself(tmp_path, monkeypatch):
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(parent_events=parent, children=[_child("task:1", "力工")])
    panel, _service, _config = _shown(tmp_path)
    try:
        _wire(panel, client, monkeypatch)
        panel.refresh_usage()
        _pump()
        ring = panel.context_ring
        ring.select_role("力工")
        assert ring.role_key() == "力工"
        assert ring.state() == "no_data", "角色没有读数就走无数据态，不静默退回主脑"
        assert ring.detail_text().split("\n")[0] == "本次请求的上下文 · 力工 · 还没有读数"
        # 但环本身留着：这是切回别的角色的唯一入口（收起就成了死路）
        assert ring.isVisible(), "别的角色还有读数时，环不许因为选中角色空着而消失"
        # 留着的环必须说清"是谁、为什么空"（不留一枚什么都不说的圈）
        assert ring.toolTip() == "本次请求的上下文 · 力工 · 还没有读数", ring.toolTip()
    finally:
        _close(panel)


def test_switching_the_conversation_returns_the_ring_to_the_main_brain(tmp_path, monkeypatch):
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(
        parent_events=parent, children=[_child("task:1", "力工")],
        child_events={"session:child1": [
            _terminal("turn:c1", 1, [_kernel_block(windowTokens=64000)])]})
    panel, _service, _config = _shown(tmp_path)
    state = {"key": "session:one"}
    try:
        _wire(panel, client, monkeypatch)
        monkeypatch.setattr(ring_mod, "session_key", lambda _panel: state["key"])
        panel.refresh_usage()
        _pump()
        ring = panel.context_ring
        ring.select_role("力工")
        assert ring.role_key() == "力工"
        state["key"] = "session:two"              # 换到另一条会话
        panel.refresh_usage()
        _pump()
        assert ring.role_key() == "main", "角色选择只在内存里、只对本次会话有效"
    finally:
        _close(panel)


def test_the_session_key_is_the_panel_session_plus_the_engine_session():
    """换会话的判据：面板会话 id + 引擎会话 id（任一变了就是另一条会话）。"""
    panel = SimpleNamespace(_current_session_id=lambda: "chat:1",
                            _harness_lane=SimpleNamespace(
                                harness_session_id=lambda: "session:parent:one"))
    first = ring_mod.session_key(panel)
    panel._harness_lane.harness_session_id = lambda: "session:parent:two"
    assert ring_mod.session_key(panel) != first
    bare = SimpleNamespace()               # 什么都没接上：空键（两段空 + 空分支），不炸
    assert ring_mod.session_key(bare) == "||"


def test_a_reopened_panel_starts_on_the_main_brain(tmp_path, monkeypatch):
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(
        parent_events=parent, children=[_child("task:1", "力工")],
        child_events={"session:child1": [
            _terminal("turn:c1", 1, [_kernel_block(windowTokens=64000)])]})
    first, _service, _config = _shown(tmp_path / "one")
    try:
        _wire(first, client, monkeypatch)
        first.refresh_usage()
        _pump()
        first.context_ring.select_role("力工")
        assert first.context_ring.role_key() == "力工"
    finally:
        _close(first)
    second, _service2, _config2 = _shown(tmp_path / "two")
    try:
        assert second.context_ring.role_key() == "main", "重开面板回到主脑（不落盘、不是设置项）"
    finally:
        _close(second)


# ================================================================ 9. 与用量刷新同拍、零新增请求
def test_the_ring_refreshes_in_the_same_beat_as_the_usage_line(tmp_path, monkeypatch):
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(parent_events=parent)
    panel, _service, _config = _shown(tmp_path)
    try:
        _wire(panel, client, monkeypatch)
        assert panel.context_ring.state() == "no_data", "还没跑过请求不许有读数"
        panel.refresh_usage()
        _pump()
        assert panel.context_ring.state() == "measured"
        assert "本对话" in panel.usage_label.text(), "用量行与环同拍刷新"
        calls = len(client.calls)
        panel.refresh_usage()
        _pump()
        assert len(client.calls) == calls, f"环引入了额外请求：{client.calls[calls:]}"
    finally:
        _close(panel)


def test_the_legacy_engine_has_no_reading_and_says_why(tmp_path):
    """旧引擎没有这项读数 ⇒ 空环 + 一句为什么（不猜、不本地估算、不摆 0%）。"""
    panel, _service, config = _shown(tmp_path)
    try:
        assert config.get("assistant_harness_engine") in (None, "", "off")
        panel.refresh_usage()
        _pump()
        ring = panel.context_ring
        assert ring.state() == "no_data"
        assert ring.fraction() is None
        assert ring.detail_text() == NO_DATA_TEXT
        assert "0%" not in ring.detail_text() and "?" not in ring.detail_text()
        # 空态整枚收起（用户裁定：顶栏不留一枚读起来像"加载失败"的空心灰环）
        assert not ring.isVisible(), "无读数时环还留在顶栏"
    finally:
        _close(panel)


def test_neither_account_mentions_the_other_ones_words(tmp_path, monkeypatch):
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(parent_events=parent)
    panel, _service, _config = _shown(tmp_path)
    try:
        _wire(panel, client, monkeypatch)
        panel.refresh_usage()
        _pump()
        ring_text = panel.context_ring.detail_text()
        usage_text = panel.usage_label.toolTip()
        assert "本对话" not in ring_text and "缓存" not in ring_text, ring_text
        assert "窗口" not in usage_text and "装配" not in usage_text, usage_text
    finally:
        _close(panel)


def test_typing_a_draft_leaves_the_ring_reading_byte_identical(tmp_path, monkeypatch):
    """草稿不进装配：输入框里没发出去的字一概不计（组成来自真实请求）。"""
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(parent_events=parent)
    panel, _service, _config = _shown(tmp_path)
    try:
        _wire(panel, client, monkeypatch)
        panel.refresh_usage()
        _pump()
        before = panel.context_ring.detail_text()
        panel.set_input_text("还没发出去的草稿，里面还有 12345 个字符的说明" * 4)
        _pump()
        assert panel.context_ring.detail_text() == before, "草稿不许进装配读数"
        assert panel.context_ring.state() == "measured"
    finally:
        _close(panel)


# ================================================================ 10. 角色三档措辞（§6）
def test_each_role_row_states_which_of_the_three_tiers_it_is_in():
    """有组成 ⇒ 已用/窗口；只有累计 ⇒ 没有装配读数；整条读不到 ⇒ 读不到（不是 0）。"""
    measured = _composition(remainingTokens=107655)
    assert ring_mod.role_text("力工", measured, has_totals=True) == (
        "力工 · 已用 12k / 128k")
    assert ring_mod.role_text("力工", _composition(windowTokens=None), has_totals=True) == (
        "力工 · 已用 12k · 窗口未知")
    assert ring_mod.role_text("力工", None, has_totals=True) == "力工 · 没有装配读数"
    assert ring_mod.role_text("审核", None, has_totals=False) == "审核 · 读不到"
    assert "0" not in ring_mod.role_text("审核", None, has_totals=False)


def test_the_school_caption_only_appears_when_roles_really_ran(tmp_path):
    """单 Agent 会话没有「鱼群」段；真派过角色才有（主脑那一行永远在）。"""
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        ring.set_view(SimpleNamespace(latest_assembly=_composition(), role_assemblies=(),
                                      roles=()))
        rows = ring.role_rows()
        assert len(rows) == 1 and rows[0][0] == "main", rows
        sheet = ring.open_sheet()
        try:
            assert [action.text() for action in ring.role_actions()] == [rows[0][1]]
            captions = [label.text() for label in sheet.findChildren(QLabel)]
            assert "鱼群" not in "\n".join(captions), captions
        finally:
            sheet.close()
    finally:
        _close(panel)


# ================================================================ 11. 复核轮（Astra P1-1..3 / ops 视觉四项）
def test_a_half_reported_merge_pair_is_a_lower_bound_not_a_complete_segment():
    """合并段（历史 = 稳定前缀 + 消息信封；动态尾 = 动态尾 + 补收）只要一侧没报，
    那一段就是**下界**：不许把"读到的部分"当成完整值（Astra P1-1 反例）。"""
    only_prefix = ring_mod.from_usage_block({
        "windowTokens": 100,
        "systemPromptTokens": 1,
        "toolSchemaTokens": 1,
        "prefixTokens": 10,                 # protocolOverheadTokens 缺
        "dynamicTailTokens": 2,
        "extraTokens": 3,
        "reservedOutputTokens": 1,
    })
    assert only_prefix.history == 10, "已读的那一段仍然照实显示"
    assert only_prefix.used_partial() is True, "缺了信封那一段 ⇒ 已用是下界"
    only_extra = ring_mod.from_usage_block({
        "windowTokens": 100, "systemPromptTokens": 1, "toolSchemaTokens": 1,
        "prefixTokens": 10, "protocolOverheadTokens": 4,
        "dynamicTailTokens": 2,             # extraTokens 缺
    })
    assert only_extra.tail == 2
    assert only_extra.used_partial() is True
    both_missing = ring_mod.from_usage_block({
        "windowTokens": 100, "systemPromptTokens": 1, "toolSchemaTokens": 1,
        "prefixTokens": 10, "dynamicTailTokens": 2,
    })
    assert (both_missing.history, both_missing.tail) == (10, 2)
    assert both_missing.used_partial() is True
    both_reported = ring_mod.from_usage_block(_kernel_block())
    assert both_reported.used_partial() is False, "两侧都报了才是完整段"
    zeros = ring_mod.from_usage_block(_kernel_block(
        protocolOverheadTokens=0, extraTokens=0))
    assert (zeros.history, zeros.tail) == (5240, 1105)
    assert zeros.used_partial() is False, "真 0 是一次读数，不是缺报"


def test_an_invalid_partner_value_is_unknown_not_a_silent_zero():
    """对侧键在但值不是有效非负整数 ⇒ 同样按"没报"处理（不许当 0 吞掉）。"""
    composition = ring_mod.from_usage_block(_kernel_block(
        protocolOverheadTokens="48", measured=None))
    assert composition is not None
    assert composition.history == 5240
    assert composition.used_partial() is True
    negative = ring_mod.from_usage_block(_kernel_block(extraTokens=-5, measured=None))
    assert negative.tail == 1105 and negative.used_partial() is True


def test_a_plan_shaped_block_needs_no_envelope_and_is_complete():
    """计划别名那组（`history` / `tail` 自成一段）没有"信封/补收"这一维：不该被标成下界。"""
    planned = ring_mod.from_usage_block(_planned_block())
    assert planned.used_partial() is False


def test_the_lower_bound_is_visible_in_the_reading_and_the_tooltip():
    composition = _no_receipt(protocolOverheadTokens=None, remainingTokens=107655)
    lines = ring_mod.tooltip_lines(composition)
    assert lines[1].startswith("已用 至少 "), lines
    assert ring_mod.accessible_name(composition).startswith("上下文占用")
    assert "至少" in ring_mod.accessible_name(composition), ring_mod.accessible_name(composition)


def test_a_zero_window_is_not_a_denominator(tmp_path):
    """窗口 0 不是一个能算比例的分母（真实窗口不会是 0）：走待补全，不做除零。"""
    composition = ring_mod.from_usage_block(_kernel_block(windowTokens=0))
    assert ring_mod.ring_state(composition) == "window_pending"
    assert ring_mod.arc_fraction(composition) is None
    ring = _widget()
    ring.set_composition(composition)
    assert ring.state() == "window_pending" and ring.fraction() is None


def test_every_composition_carries_its_role_on_all_three_paths():
    """主脑 / 投影 child / `usage.query` latest child 三条路都要把角色写进组成（Astra P1-3）。"""
    main = ring_mod.latest_assembly(
        [("turn:a", {"requests": [{"contextComposition": _kernel_block()}]})],
        role=ring_mod.ROLE_MAIN)
    assert main is not None and main.role == ring_mod.ROLE_MAIN
    child_projection = ring_mod.latest_assembly(
        [("turn:c", {"requests": [{"contextComposition": _kernel_block()}]})], role="力工")
    assert child_projection.role == "力工"
    child_latest = ring_mod.composition_in(
        {"requests": [{"contextComposition": _kernel_block()}]}, role="审核")
    assert child_latest.role == "审核"


def test_the_view_fills_the_role_of_every_assembly(tmp_path, monkeypatch):
    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(
        parent_events=parent, children=[_child("task:1", "力工")],
        child_events={"session:child1": [
            _terminal("turn:c1", 1, [_kernel_block(windowTokens=64000)])]})
    panel, _service, _config = _shown(tmp_path)
    try:
        _wire(panel, client, monkeypatch)
        panel.refresh_usage()
        _pump()
        from pet.assistant import conversation_usage as conv

        view = conv.snapshot(panel)
        assert view.latest_assembly.role == ring_mod.ROLE_MAIN
        assert [composition.role for _label, composition in view.role_assemblies] == ["力工"]
        ring = panel.context_ring
        assert ring.composition().role == ring_mod.ROLE_MAIN
        ring.select_role("力工")
        assert ring.composition().role == "力工"
    finally:
        _close(panel)


def test_a_legacy_role_entry_without_a_role_still_names_itself():
    """外层标签是唯一真源：组成里 role 为空时按外层补齐（旧缓存/旧数据也不出"角色未知"）。"""
    composition = ring_mod.from_usage_block(_kernel_block())
    assert composition.role == ""
    ring = _widget()
    ring.set_view(SimpleNamespace(latest_assembly=composition,
                                  role_assemblies=(("力工", composition),), roles=()))
    assert ring.roles()[0][2].role == ring_mod.ROLE_MAIN
    assert ring.roles()[1][2].role == "力工"


def test_the_session_key_names_the_branch_and_an_unknown_branch_is_not_a_wildcard(monkeypatch):
    from pet.assistant import message_recall

    panel = SimpleNamespace(_current_session_id=lambda: "chat:1",
                            _harness_lane=SimpleNamespace(
                                harness_session_id=lambda: "session:parent:one"),
                            config=None)
    monkeypatch.setattr(message_recall, "current_branch", lambda _cfg, _sid: "")
    default_key = ring_mod.session_key(panel)
    monkeypatch.setattr(message_recall, "current_branch",
                        lambda _cfg, _sid: "branch:new")
    assert ring_mod.session_key(panel) != default_key, "同 session 换分支必须是另一个键"
    monkeypatch.setattr(message_recall, "current_branch",
                        lambda _cfg, _sid: (_ for _ in ()).throw(RuntimeError("读不到")))
    assert ring_mod.session_key(panel).endswith(ring_mod.BRANCH_UNKNOWN)


def test_switching_the_branch_of_the_same_session_returns_to_the_main_brain(
        tmp_path, monkeypatch):
    from pet.assistant import message_recall

    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(
        parent_events=parent, children=[_child("task:1", "力工")],
        child_events={"session:child1": [
            _terminal("turn:c1", 1, [_kernel_block(windowTokens=64000)])]})
    branch = {"value": ""}
    monkeypatch.setattr(message_recall, "current_branch",
                        lambda _cfg, _sid: branch["value"])
    panel, _service, _config = _shown(tmp_path)
    try:
        _wire(panel, client, monkeypatch)
        panel.refresh_usage()
        _pump()
        ring = panel.context_ring
        ring.select_role("力工")
        assert ring.role_key() == "力工"
        branch["value"] = "branch:new"        # 同一条会话，撤回后换到新分支
        panel.refresh_usage()
        _pump()
        assert ring.role_key() == "main", "换了分支就不许带着旧选择（不串分支）"
    finally:
        _close(panel)


def test_an_unreadable_branch_does_not_carry_a_cross_branch_selection(
        tmp_path, monkeypatch):
    from pet.assistant import message_recall

    parent = [_terminal("turn:a", 1, [_kernel_block(remainingTokens=107655)])]
    client = _FixtureClient(parent_events=parent, children=[_child("task:1", "力工")])
    monkeypatch.setattr(message_recall, "current_branch", lambda _cfg, _sid: "")
    panel, _service, _config = _shown(tmp_path)
    try:
        _wire(panel, client, monkeypatch)
        panel.refresh_usage()
        _pump()
        ring = panel.context_ring
        ring.select_role("力工")
        assert ring.role_key() == "力工"
        def _broken(_cfg, _sid):
            raise RuntimeError("读不到")

        monkeypatch.setattr(message_recall, "current_branch", _broken)
        panel.refresh_usage()
        _pump()
        assert ring.role_key() == "main", "读不到分支就只能保守回主脑"
    finally:
        _close(panel)


def test_the_estimated_state_is_a_dashed_track_and_a_solid_grey_arc():
    """估算靠**轨道线型 + 弧色**区分，不靠短弧的虚线（9.6% 的短弧上虚线看不见）。"""
    composition = _estimated()
    assert ring_mod.arc_dashed(composition) is False, "弧恒为实线"
    assert ring_mod.arc_color(composition) == theme.INK_3
    assert ring_mod.track_dashed(composition) is True, "虚线在轨道上"
    ring = _widget()
    ring.set_composition(composition)
    assert ring.arc_dashed() is False and ring.track_dashed() is True
    # 小比例与大比例都要能分辨
    for fraction in (0.096, 0.72):
        ring.set_composition(_composition(measured=None, windowTokens=128000,
                                          dynamicTailTokens=int(128000 * fraction) - 11240))
        assert ring.fraction() == pytest.approx(fraction, abs=0.002)
        assert ring.track_dashed() is True and ring.arc_dashed() is False


def test_the_overflow_marker_sits_on_the_ring_at_twelve_oclock():
    """过载那枚点是"环上的记号"（骑在 12 点环径上），不是环外的一粒尘。"""
    assert ring_mod.MARKER_RADIUS == 1.5
    marker = ring_mod.marker_center(_overflow())
    center = ring_mod.ring_center()
    assert marker == (center[0], center[1] - ring_mod.arc_radius())
    ring = _widget()
    ring.set_composition(_overflow())
    assert ring.marker_center() == marker


def test_the_sheet_states_the_percentage_once_and_the_tooltip_keeps_it(tmp_path):
    """浮层里百分比只在标题行；悬停那一行也带百分比（两处各说一次，不重复）。"""
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        ring.set_composition(_measured(remainingTokens=107655))
        assert ring.toolTip() == "本次请求的上下文 · 9.6% · 点开看明细", ring.toolTip()
        sheet = ring.open_sheet()
        try:
            text = _sheet_labels(sheet)
            assert text.count("9.6%") == 1, text
            assert "已用 12k / 128k" in text, text
            assert "已用 12k / 128k · 9.6%" not in text, text
        finally:
            sheet.close()
    finally:
        _close(panel)


def _right_column(sheet) -> list[tuple[int, int]]:
    """浮层里"右列"那几格（标题百分比 / 已用行口径 / 事实数值）的盒。"""
    block = sheet.findChild(QWidget, "assistant-context-block")
    return [(label.mapTo(block, QPoint(0, 0)).x() + label.width(), label.width())
            for label in block.findChildren(QLabel)
            if label.property("rightColumn")]


def test_the_sheet_right_column_shares_one_right_edge(tmp_path):
    """标题行、已用行与事实数值列共用同一条右缘（同一右边距，不各说各的）。"""
    panel, _service, _config = _shown(tmp_path)
    try:
        ring = panel.context_ring
        ring.set_composition(_measured(remainingTokens=107655))
        sheet = ring.open_sheet()
        try:
            edges = _right_column(sheet)
            assert len(edges) >= 8, edges          # 1 百分比 + 1 口径 + 6 事实
            rights = {right for right, _width in edges}
            assert len(rights) == 1, edges
        finally:
            sheet.close()
    finally:
        _close(panel)


# ================================================================ 12. 真内核联调（真实 provider 回执与窗口）
def test_a_provider_report_is_the_used_number_when_it_arrives():
    """内核契约：**有回执就用回执**，四段只是估算的拆分。

    真实请求里供应商报的输入可能远大于装配的估算（估算按字节算），所以"已用"必须取
    回执值，否则真实超窗的请求在环上永远显示"没满"（联调实测：provider 报 140,072，
    装配只估到 11,291）。
    """
    reported = ring_mod.from_usage_block(_kernel_block(
        measured={"inputTokens": 140072}, estimatedInputTokens=11291))
    assert reported.measured == 140072
    assert reported.used() == 140072, "有回执时已用 = 回执值（不是估算的拆分之和）"
    assert reported.used_partial() is False, "回执是精确读数，不是下界"
    # 没有回执的同一份装配仍然按拆分求和，并且仍可能是下界
    estimate = ring_mod.from_usage_block(_kernel_block(measured=None))
    assert estimate.used() == 12345
    # 回执比窗口大 ⇒ 过载（不 clamp、百分比按实情）
    assert ring_mod.ring_state(reported) == "overflow"
    assert ring_mod.percent_text(reported.used() / reported.window) == "109%"
    assert ring_mod.arc_fraction(reported) == 1.0
    lines = ring_mod.tooltip_lines(reported)
    assert lines[1] == "已用 140k / 128k · 109%", lines
    assert "超过窗口" in "\n".join(lines)


def test_a_missing_segment_with_a_receipt_is_not_a_lower_bound():
    """回执到了以后，"已用"不再是下界（缺报只影响那一段事实行）。"""
    receipt = ring_mod.from_usage_block(_kernel_block(
        toolSchemaTokens=None, measured={"inputTokens": 12345}))
    assert receipt.used() == 12345
    assert receipt.used_partial() is False
    assert ring_mod.tooltip_lines(receipt)[1] == "已用 12k / 128k · 9.6%"
    assert "工具 未报" in "\n".join(ring_mod.tooltip_lines(receipt))


# ================================================================ 13. 长角色名（Astra P2-2 的扫描性）
def test_a_long_role_name_is_elided_in_the_title_and_fully_kept_in_the_tooltip(tmp_path):
    """角色名（真子任务里就是 task id）太长时省略一行，不裁字、不换行，完整名进 tooltip。"""
    panel, _service, _config = _shown(tmp_path)
    long_label = "task:1795397173456-0001-给圆环用的子任务"
    composition = _measured(remainingTokens=107655)
    try:
        ring = panel.context_ring
        ring.set_view(SimpleNamespace(
            latest_assembly=composition,
            role_assemblies=((long_label, composition),),
            roles=((long_label, None),)), key="session:long", certain=True)
        ring.select_role(long_label)
        sheet = ring.open_sheet()
        try:
            titles = [label for label in sheet.findChildren(QLabel)
                      if label.text().startswith("本次请求的上下文")]
            assert titles, "标题行不见了"
            title = titles[0]
            assert title.text() != f"本次请求的上下文 · {long_label}", "长名没有被省略"
            assert title.toolTip() == f"本次请求的上下文 · {long_label}", title.toolTip()
            assert title.text().endswith("…"), title.text()
            metrics = QFontMetrics(title.font())
            assert metrics.horizontalAdvance(title.text()) <= title.width(), (
                title.text(), title.width())
        finally:
            sheet.close()
    finally:
        _close(panel)


# ================================================================ 14. 总量实测 / 分项估算（Astra 第三轮 P1-4）
#: 真机形状：回执 140,072，装配只估到 11,291（拆分远小于总量）。
RECEIPT_TEXT = "\n".join((
    "本次请求的上下文 · 主脑 · 总量实测",
    "已用 140k / 128k · 109%",
    "超过窗口：按实情显示，不做截断",
    "分项估算 · 系统 4.1k · 工具 1.9k",
    "历史 5.2k · 动态尾 130k",
    "预留输出 8k · 剩余 未知",
))


def _receipt_over_window() -> "ring_mod.ContextComposition":
    """回执 140,072 对 128,000 的窗口（真实联调里就是这么造出 overflow 的）。"""
    return _composition(measured={"inputTokens": 140072}, remainingTokens=None,
                        dynamicTailTokens=129760)


def test_a_measured_total_never_passes_the_split_off_as_measured(tmp_path):
    """总量是回执、拆分是估算：三处口径（tooltip / 明细 / 读屏）都要说清谁是谁。"""
    composition = _receipt_over_window()
    lines = ring_mod.tooltip_lines(composition)
    assert lines == tuple(RECEIPT_TEXT.split("\n")), lines
    assert len(lines) <= 6, f"tooltip 超过 6 行：{len(lines)}"
    assert ring_mod.total_is_measured(composition) is True
    assert ring_mod.split_is_estimated(composition) is True, (
        "内核今天没有分项实测来源：拆分必须说成估算")
    # 读屏名称点明"总量实测"，描述（= 明细那几块）点明"分项估算"
    name = ring_mod.accessible_name(composition)
    assert "总量实测" in name, name
    ring = _widget()
    ring.set_composition(composition)
    assert ring.accessibleDescription() == ring.detail_text()
    assert "分项估算" in ring.accessibleDescription()
    # 明细面板：已用行右端是"总量实测"，事实块上方一行脚注点名分项估算
    title, percent, used, basis = ring_mod.sheet_head(composition)
    assert (title, percent) == ("本次请求的上下文", "109%")
    assert used == "已用 140k / 128k", used
    assert basis == "总量实测", basis
    note = ring_mod.split_note_text(composition)
    assert note == "分项估算", note
    sheet = ring.open_sheet()
    try:
        labels = [label.text() for label in sheet.findChildren(QLabel) if label.text()]
        assert "总量实测" in labels, labels
        assert "分项估算" in labels, labels
        # 口径版本号是内部标识：不上屏（用户裁定），只进诊断日志
        assert not any(composition.estimator_version in text for text in labels), labels
        # 事实格仍是内核给的拆分（估算），不因为回执大就改写
        assert "4.1k" in labels and "1.9k" in labels, labels
        # 百分比仍然只说一次
        assert "\n".join(labels).count("%") == 1, labels
    finally:
        sheet.close()
    # 未发送草稿/其他都没关系：这里只钉"谁被测过"
    assert "107,655" not in "\n".join(lines), "剩余缺报不许硬算"


def test_an_estimate_without_a_receipt_is_stated_as_estimated_end_to_end():
    """没有回执 ⇒ 整份都是估算：标题说估算、总量带「约」、末行只说性质（不冒充实测）。"""
    composition = _estimated()
    lines = ring_mod.tooltip_lines(composition)
    assert lines[0].endswith("· 估算"), lines
    assert lines[1].startswith("约 "), lines
    # 口径版本号哪一层都不上屏（用户裁定）：明细末行只说性质
    assert lines[-1] == "估算 · 还没发出去的输入不算", lines
    assert "pet-context-bytes" not in "\n".join(lines)
    assert "总量实测" not in "\n".join(lines)
    assert ring_mod.total_is_measured(composition) is False
    assert ring_mod.split_note_text(composition) == "", "整体估算时不必再标分项"
    assert "总量实测" not in ring_mod.accessible_name(composition)


def test_the_split_says_measured_only_if_the_kernel_ever_measures_it(monkeypatch):
    """内核哪天给出分项实测来源，只改 `split_is_estimated` 一处就能换口径（不编版本）。"""
    composition = _composition(measured={"inputTokens": 12345}, remainingTokens=107655)
    monkeypatch.setattr(ring_mod, "split_is_estimated", lambda _composition: False)
    assert ring_mod.split_note_text(composition) == "分项实测"
    lines = ring_mod.tooltip_lines(composition)
    assert lines[-1] == "分项实测", lines
    assert "分项估算" not in "\n".join(lines)


# ================================================================ 15. 工具段口径：attached vs 装配计费
def test_an_assembly_charge_is_named_on_the_tool_segment():
    """内核把"工具表只是计费"标在 `toolSchemaBasis` 上：产品必须把它带出来，不能当 attached。

    v2 内核（`01b7b662…`）的长度收口就是这样一行：`tools=9931`、`basis=assembly_charge`
    （工具表并没有随请求发出去，但装配按它计了费）。
    """
    charged = ring_mod.from_usage_block(_kernel_block(toolSchemaBasis="assembly_charge"))
    assert charged.tool_basis == "assembly_charge"
    lines = ring_mod.tooltip_lines(charged)
    assert "工具 1.9k（计入）" in lines[2], lines
    assert len(lines) <= 6, lines
    assert "工具定义按整份计入" in ring_mod.split_note_text(charged), (
        ring_mod.split_note_text(charged))
    # 定义式否定（"不是真随请求发出的部分"）已经在文案层删掉：只留能用上的那半句
    assert "不是真随请求发出" not in ring_mod.split_note_text(charged)
    attached = ring_mod.from_usage_block(_kernel_block())
    assert attached.tool_basis == "attached"
    assert "（计费）" not in "\n".join(ring_mod.tooltip_lines(attached))
    assert "装配计费" not in ring_mod.split_note_text(attached)
    # 明细面板：工具那一行照旧是那个数，口径改写在同一行的脚注里（不新增列）
    ring = _widget()
    ring.set_composition(charged)
    sheet = ring.open_sheet()
    try:
        labels = [label.text() for label in sheet.findChildren(QLabel) if label.text()]
        assert "1.9k" in labels, labels
        assert any("工具定义按整份计入" in text for text in labels), labels
    finally:
        sheet.close()


def test_the_tool_basis_is_unknown_when_the_kernel_does_not_say():
    """旧行没有 `toolSchemaBasis`：不猜、不加「计费」，也不假装 attached。"""
    block = _kernel_block()
    block.pop("toolSchemaBasis", None)
    composition = ring_mod.from_usage_block(block)
    assert composition.tool_basis == ""
    assert "（计费）" not in "\n".join(ring_mod.tooltip_lines(composition))
