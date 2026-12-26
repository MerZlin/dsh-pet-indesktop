# -*- coding: utf-8 -*-
"""圆环文案层（P2 #8）：L1 少一点"装配"行话，估算版本进 L2，实测/估算仍然分得清。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` #8）：只改文案层——
L0 圆环不变；L1 悬停用"本次请求/上下文"替掉过多装配术语、估算版本等进 L2 详情；
"总量实测 / 分项估算"必须仍然清楚；上游没报 remaining 就继续是未知，
**不许**自己算 `window - used - reserved` 冒充精确。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from pet.assistant import context_ring as ring  # noqa: E402


class _Composition:
    """圆环要的那几个字段（与 `ContextComposition` 同名；数值取自真机读数形状）。"""

    def __init__(self, *, estimated=False, measured=None, version="pet-context-bytes-v1"):
        self.window = 131072
        self.estimated = estimated
        self.measured = measured
        self.system = 1247
        self.tools = 10035
        self.history = 16
        self.tail = 30
        self.reserved = 8192
        self.remaining = None          # 上游没报：必须继续是"未知"
        self.estimator_version = version
        self.tool_basis = "attached"
        self.partial = False

    def used(self):
        return 1200

    def used_partial(self):
        return False


def test_l1_speaks_about_this_request_not_about_assembly():
    lines = ring.tooltip_lines(_Composition(estimated=True))
    head = lines[0]
    assert "本次请求" in head, head
    assert "装配" not in " ".join(lines), lines
    # 实测/估算的性质仍然说得清
    assert "估算" in head or any("估算" in line for line in lines), lines


def test_l1_keeps_measured_and_split_wording_clear():
    measured = _Composition(estimated=False, measured={"inputTokens": 1200})
    lines = ring.tooltip_lines(measured)
    head = lines[0]
    assert "总量实测" in head, head
    assert any("分项估算" in line for line in lines), lines


def test_the_estimator_version_is_a_diagnostic_and_never_reaches_the_screen():
    """口径版本号是内部标识（用户 2026-11 裁定）：悬停、明细面板都不写，只进诊断日志。

    以前这行脚注上屏成「分项估算（版本 pet-context-bytes4-v1）」——用户读到它既不能
    判断这个数可不可信，也不能做任何动作。唯一出口是 `_note_estimator_version` 的日志。
    """
    comp = _Composition(estimated=False, measured={"inputTokens": 1200})
    assert comp.estimator_version
    # 版本仍然随组成对象带着（审计/诊断要读得到），只是不上屏
    assert comp.estimator_version == "pet-context-bytes-v1"
    note = ring.split_note_text(comp)
    assert note == "分项估算", note
    assert comp.estimator_version not in note
    for surface in (ring.hover_text(comp), "\n".join(ring.tooltip_lines(comp)),
                    ring.sheet_text(comp), ring.accessible_name(comp)):
        assert comp.estimator_version not in surface, surface


def test_remaining_stays_unknown_and_is_never_back_computed():
    comp = _Composition(estimated=False, measured={"inputTokens": 1200})
    facts = dict(ring.composition_facts(comp))
    assert facts["剩余"] == "未知", facts
    # 明细面板末行说清"上游没报"，而不是自己拿 window-used-reserved 算一个精度出来
    note = ring.sheet_footnote(comp)
    assert note == ring.REMAINING_FOOTNOTE, note
    assert "暂不可知" in note and "服务未提供这一项" in note, note
    assert str(comp.window - comp.used() - comp.reserved) not in note, note


def test_the_sheet_title_uses_the_same_words_as_l1():
    comp = _Composition(estimated=True)
    assert ring.title_text(comp).startswith("本次请求"), ring.title_text(comp)
    assert "装配" not in ring.title_text(comp)
