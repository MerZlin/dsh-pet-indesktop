# -*- coding: utf-8 -*-
"""紧凑 token 显示（用户最新要求）：一把尺，`514k / 1M tokens` 这种写法。

口径（`PRODUCT-EXPANSION-REQUEST-2026-11-22.md` 末段）：
十进制 1000 / 1M；必要的一位小数，去掉无意义的 `.0`；<1000 用整数；
底层真实整数、缓存账、预算一个字不改；估算/未知/总量实测的性质不许丢；
详情/tooltip 必须能查回准确整数（紧凑值不能伪装精确）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])

from pet.assistant import context_ring as ring
from pet.assistant import harness_usage as usage_mod


# ---------------------------------------------------------------- 格式器边界
@pytest.mark.parametrize("value,expected", [
    (0, "0"),
    (1, "1"),
    (999, "999"),
    (1000, "1k"),
    (1200, "1.2k"),
    (1500, "1.5k"),
    (5141, "5.1k"),
    (12000, "12k"),
    (128000, "128k"),
    (514092, "514k"),
    (999000, "999k"),
    (999400, "999k"),
    # 1000k 这种写法不许出现：四舍五入到 1000 的那一档进位成 1M
    (999500, "1M"),
    (999949, "1M"),
    (999999, "1M"),
    (1_000_000, "1M"),
    (1_200_000, "1.2M"),
    (2_000_000, "2M"),
    (10_000_000, "10M"),
    # 溢出（比 M 再大一档）：同样十进制、不丢位数、不崩
    (1_500_000_000, "1.5B"),
])
def test_compact_tokens_boundaries(value, expected):
    assert usage_mod.compact_tokens(value) == expected


def test_compact_tokens_never_rounds_a_small_number_into_a_wrong_scale():
    # 999 → 999（不是 1k）；1000 → 1k（不是 999）
    assert usage_mod.compact_tokens(999) == "999"
    assert usage_mod.compact_tokens(1000) == "1k"
    # 一位小数只在必要的时候出现
    assert "." not in usage_mod.compact_tokens(12000)
    assert "." not in usage_mod.compact_tokens(2_000_000)


def test_compact_tokens_handles_missing_and_bad_input():
    assert usage_mod.compact_tokens(None) == "未知"
    assert usage_mod.compact_tokens(-5) == "0"


# ---------------------------------------------------------------- 用量行
def _totals(**kwargs):
    base = dict(input=513_000, output=1_092, cached=400_000, requests=3,
                measured=3, cache_reported=3, cache_unreported=0,
                missing=0, truncated=False, complete=True)
    base.update(kwargs)
    return usage_mod.TurnTotals(**base)


def test_the_conversation_line_uses_the_compact_ruler():
    line = usage_mod.conversation_line(totals=_totals(), turns=3)
    assert "514k tokens" in line, line          # 514,092 → 514k
    assert "514,092" not in line, "紧凑行里不再出现千分位整串"
    # 缓存率仍是百分数（不受紧凑尺影响）
    assert "缓存" in line


def test_the_conversation_detail_is_compact_too():
    """2026-11-23 用户二次纠正：详情/tooltip 也只用紧凑尺，不摆完整长整数。"""
    detail = usage_mod.conversation_detail(totals=_totals())
    text = detail if isinstance(detail, str) else chr(10).join(detail)
    assert "合计 514k" in text, text
    assert "输入 513k" in text, text
    assert "输出 1.1k" in text, text
    assert "514,092" not in text and "513,000" not in text, text
    assert "实测 3/3 次" in text


def test_an_estimated_line_keeps_the_approx_word_and_the_unknown_cache():
    totals = _totals(input=1_000_900, output=100, cache_reported=0,
                     cache_unreported=3, missing=3, measured=0)
    line = usage_mod.conversation_line(totals=totals, turns=1)
    assert "约 1M tokens" in line, line
    assert "缓存未知" in line


def test_a_partial_lower_bound_keeps_its_at_least_wording():
    text = usage_mod.assembly_used_text(1200, 131072, partial=True)
    assert "至少" in text, text
    assert "1.2k" in text and "131k" in text, text


# ---------------------------------------------------------------- 圆环（L1/L2 同一把尺）
class _Composition:
    window = 131072
    estimated = False
    measured = {"inputTokens": 1200}
    system = 1247
    tools = 10035
    history = 16
    tail = 30
    reserved = 8192
    remaining = None
    estimator_version = "pet-context-bytes-v1"
    tool_basis = "attached"

    def used(self):
        return 1200

    def used_partial(self):
        return False


def test_the_ring_uses_the_same_ruler_as_the_usage_line():
    lines = ring.tooltip_lines(_Composition())
    assert "已用 1.2k / 131k" in "\n".join(lines), lines
    # 悬停那一行同样只走紧凑尺（不上屏完整整数）
    hover = ring.hover_text(_Composition())
    assert "%" in hover and "1,200" not in hover, hover
    facts = dict(ring.composition_facts(_Composition()))
    assert facts["系统"] == "1.2k", facts
    assert facts["工具"] == "10k", facts
    assert facts["历史"] == "16", facts


def test_the_ring_sheet_has_no_long_integer_line_anymore():
    """圆环只留紧凑的已用/窗口与测量性质；完整整数留给原始证据。"""
    assert ring.exact_values_text(_Composition()) == "", "准确值那一行已按用户要求去掉"
    text = ring.sheet_text(_Composition())
    assert "1,200" not in text and "131,072" not in text, text
    assert "已用 1.2k / 131k" in text, text
    # 「剩余未知」的性质仍然在详情里（紧凑尺不参与判定）
    assert dict(ring.composition_facts(_Composition()))["剩余"] == "未知"


def test_compact_never_touches_the_measured_or_cache_facts():
    comp = _Composition()
    assert ring.total_is_measured(comp) is True
    assert usage_mod.compact_tokens(1_000_000) == "1M"
    # 实测性质由同一组函数给出，紧凑格式化不参与判定
    assert ring.ring_state(comp) != ring.STATE_NO_DATA


# ------------------------------------------------ 可见面守卫（用户二次纠正）
#: 千分位长整数（`104,807` 这种）与"准确值"括注都**不许**出现在任何上屏文字里。
import re as _re  # noqa: E402

_THOUSANDS = _re.compile(r"\d{1,3}(?:,\d{3})+")
_FORBIDDEN_LABELS = ("准确值", "（上面是", "精确值")


def _visible_strings() -> dict[str, str]:
    """所有会被用户读到的字符串（一处一处点名，扫的是**渲染结果**不是源码）。"""
    totals = _totals()
    comp = _Composition()
    out = {
        "usage_line": usage_mod.conversation_line(totals=totals, turns=3),
        "usage_detail": usage_mod.conversation_detail(
            totals=totals, roles=[("力工", _totals(input=120_000, output=900))]),
        "usage_request": "\n".join(usage_mod.detail_lines({
            "requests": [{"requestId": "r1", "requestKind": "answer",
                          "usageSource": "provider_reported",
                          "inputTokens": 104_807, "outputTokens": 1_092,
                          "cachedInputTokens": 99_999}],
            "usageComplete": True,
        })),
        "ring_l1": "\n".join(ring.tooltip_lines(comp)),
        "ring_hover": ring.hover_text(comp),
        "ring_l2": ring.sheet_text(comp),
        "ring_role": ring.role_text("力工", comp, has_totals=True),
        "ring_accessible": ring.accessible_name(comp),
    }
    return out


def test_no_visible_surface_prints_a_thousands_separated_integer():
    for name, text in _visible_strings().items():
        found = _THOUSANDS.search(str(text))
        assert found is None, (name, found.group(0) if found else "", text)


def test_no_visible_surface_carries_an_exact_value_appendix():
    for name, text in _visible_strings().items():
        for label in _FORBIDDEN_LABELS:
            assert label not in str(text), (name, label, text)


def test_the_window_presets_only_show_compact_labels():
    from pet.assistant.settings_sections import WINDOW_PRESETS
    from PySide6.QtWidgets import QComboBox

    from pet.assistant.settings_sections import ModelFactsEditor

    editor = ModelFactsEditor(self_disclosure=False)
    editor.reset([{"id": "m-1", "facts": {}}], "m-1", connection="conn:one", known={})
    try:
        labels = [editor.window_combo.itemText(i)
                  for i in range(editor.window_combo.count())]
        assert labels == ["256k", "500k", "700k", "1M", "自定义…"], labels
        for label in labels:
            assert _THOUSANDS.search(label) is None, label
        # 自定义输入仍然接受准确正整数（唯一必要的原始输入）
        editor.window_combo.setCurrentIndex(editor.window_combo.findData("custom"))
        editor.window_edit.setText("104807")
        assert editor.window_edit.text() == "104807"
        entry = editor.edits[("conn:one", "m-1")]["contextWindow"]
        assert entry["value"] == 104807, entry
        # 保存后**标签/说明**里不回显长串（组合框文案仍是紧凑/自定义）
        assert editor.window_combo.currentText() == "自定义…"
    finally:
        editor.deleteLater()


def test_the_internal_formatter_still_speaks_exact_integers():
    """内部/证据面仍用真实整数（守卫只约束**上屏**）。"""
    assert usage_mod.thousands(104_807) == "104,807"
    assert usage_mod.compact_tokens(104_807) == "105k"
