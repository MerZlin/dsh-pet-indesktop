# -*- coding: utf-8 -*-
"""C3 UI 评审批 B 的机器判据（`evidence/45/c3-ui-review/REVIEW-opus55.md` P1/P2/P3/P6/P7）。

评审给了"改哪里、怎么改"，本文件给的是**上屏事实**，不是截图：五种状态各自的
用户可见结果都必须能在离屏环境里量出来。

覆盖五条（编号沿用评审 §1）：

1. **P1 步骤行回写状态行**：长任务进行中，底部状态行跟着最后一条播报走（真实溢出
   40+ 步，不是 mock 时序），并且**用户上翻之后状态行照常刷新**——状态行在滚动区
   之外，这条断言就是防"下一批把它挪进滚动区"的钉子；
2. **P2 `pendingItems`**：缺判据时清空旧问题；其他待办显示数量，详情逐条保留；
3. **P3 `inconclusive` 不再走 `fail()`**：节点说「未判定」而不是「失败」/「没做成」，
   结论行只写一次；这一档的产品 outcome 仍是 `failed`（Harness 第五终态
   `delivered_unverified` 是另一档，不落四值）；
4. **P6 取消态去重**：同一个气泡里"停下"这件事只说一次（结论行不再复述），而落盘
   判据（正文末标记）照旧成立；
5. **P7 空态上留白**（2026-11-18 台账 C 落地）：细头下沿到第一行内容的留白收到
   一条内容轴（实测 60px = 上边距 28 + 轴 32；改前 163px，评审真字体下 176px），
   且 `panel` 的 `conversation_stack` / `empty_page` 结构不动。

所有面板用例都用 `Config(base=tmp_path)` 的隔离根（`_panel_at` 里显式断言），
真实用户配置目录一个字节都不碰。
"""

from __future__ import annotations

import os
import types
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from pet.assistant import cards as asst_cards  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import plan as plan_mod  # noqa: E402
from pet.assistant import problem_notice  # noqa: E402
from pet.assistant import terminal_report as report_mod  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
import pytest
import sys

app = QApplication.instance() or QApplication([])

#: 视口尺寸取评审截图那一档：40 条步骤行 + 正文在这里**真的**溢出（`maximum > 0`）。
VIEW = (940, 680)

INCONCLUSIVE_STATE = "无法判定是否做成 · 缺少独立判据"


def _start(panel, service, text: str = "跑一批任务") -> str:
    panel.set_input_text(text)
    panel.send_message()
    request_id = service.sent[-1][2]
    service.started.emit(request_id)
    _pump_deferred()
    return request_id


def _emit_steps(panel, service, request_id: str, count: int = 40) -> list[str]:
    """40+ 条步骤行 + 一段真正文。

    只灌步骤行不够：系统的自动折叠会把它们收成「N 步 ›」一行，`conversation` 就不会
    溢出。长任务的真实形状是"正文在长 + 步骤在推进"，两者一起才有 >0 的滚动范围。

    正文条数是**实测**的，不是随手写的：F10（工具详情默认折叠）之后，同样的 40 条
    步骤行 + 8 段正文在 940×680 上量出 `maximum == 0`——内容不再溢出，于是"上翻"
    这件事没有东西可翻（红：本文件两条 P1 用例的 `bar.maximum() > 0` 断言）。这不是
    断言该放松，而是夹具要跟上新的呈现：24 段正文实测 `maximum == 520`，留出与视口
    尺寸无关的余量。加内容而不是放宽判据。
    """
    lines = []
    for index in range(count):
        line = f"📄 正在读取：第 {index + 1} 份文件-{index * 7}.docx"
        lines.append(line)
        service.activity.emit(request_id, "status", line)
    for _ in range(24):
        service.delta.emit(request_id, "这一行是长任务的正文，用来把内容撑到需要滚动的高度。" * 3)
    _pump_deferred()
    return lines


def _shown_texts(widget) -> list[str]:
    """这一格气泡里**屏幕上看得到**的文字（隐藏控件不算）。"""
    return [label.text() for label in widget.findChildren(QLabel)
            if not label.isHidden() and label.text().strip()]


# ------------------------------------------------------------------ P2 pendingItems
class _ProblemRecorder:
    """只记下问题行登记了什么（`_note_pending_items` 的全部副作用就这一处）。"""

    def __init__(self) -> None:
        self.problems: dict = {}

    def _set_problem(self, key: str, text: str, *, detail: str = "") -> None:
        self.problems[str(key)] = (str(text), str(detail))

    def _clear_problem(self, key: str) -> bool:
        return self.problems.pop(str(key), None) is not None


def _inconclusive_view():
    from tests.test_assistant_harness_verification_inconclusive import _inconclusive_projection

    return _inconclusive_projection()


def test_missing_criteria_pending_items_clear_the_previous_problem():
    from tests.test_delivered_unverified_surface import _fifth_terminal_view

    host = types.SimpleNamespace(panel=_ProblemRecorder())
    for view in (_inconclusive_view(), _fifth_terminal_view()):
        assert view.pending_items
        host.panel._set_problem(problem_notice.PROBLEM_VERIFICATION, "上一轮待办")
        lane_mod.HarnessLane._note_pending_items(host, view)
        assert problem_notice.PROBLEM_VERIFICATION not in host.panel.problems


def _pending_problem(items):
    host = types.SimpleNamespace(panel=_ProblemRecorder())
    view = types.SimpleNamespace(harness_reason_codes=({"code": "verification_failed"},),
                                 pending_items=items)
    lane_mod.HarnessLane._note_pending_items(host, view)
    return host.panel.problems[problem_notice.PROBLEM_VERIFICATION]


def test_pending_items_count_only_nonblank_lines_and_keep_their_order():
    title, detail = _pending_problem(("核对日期", "  ", "确认附件"))
    assert title == lane_mod.PENDING_ITEMS_NOTICE.format(count=2)
    assert detail.splitlines() == ["待处理项：", "核对日期", "确认附件"]


def test_unknown_pending_item_is_preserved_in_detail_only():
    strange = "some future harness hint nobody mapped yet: check the widget"
    title, detail = _pending_problem((strange,))
    assert title == lane_mod.PENDING_ITEMS_NOTICE.format(count=1)
    assert detail.splitlines() == ["待处理项：", strange]


# ------------------------------------------------------------------ P3 inconclusive
def test_the_inconclusive_bubble_says_unjudged_not_failed():
    """P3：气泡节点按档取「未判定：」，结论行写终态自己那句（不是"这一轮没做成"）。"""
    bubble = asst_cards.AssistantBubble(
        asst_cards.ROLE_ASSISTANT, "写完了，但没有任何判据。")
    try:
        bubble.inconclusive(INCONCLUSIVE_STATE,
                            "为什么：no verification spec was supplied")
        assert "未判定：" in bubble.runtime_row.accessibleDescription()
        assert bubble.runtime_text.text() == INCONCLUSIVE_STATE
        assert "没做成" not in bubble.runtime_text.text()
        assert not bubble.steps_text(), "没有真实步骤时不伪造一条终态步骤"
        assert bubble.conclusion() == INCONCLUSIVE_STATE, bubble.conclusion()
    finally:
        bubble.deleteLater()
        _pump_deferred()


def test_the_harness_terminal_routing_keeps_the_four_verdicts_apart():
    """P3：Harness 那条路（评审截图 03 的真实来源）同源判据，且四值分流不串档。"""
    view = _inconclusive_view()
    assert lane_mod.bubble_terminal_verb(view) == "inconclusive", (
        f"Harness 终态的落地方式认错了：{lane_mod.bubble_terminal_verb(view)!r}")
    failed = types.SimpleNamespace(
        terminal_state="failed", reason_codes=(reason.REASON_FAILED,),
        job_view=lambda: {"status": jobs_mod.STATUS_FAILED})
    assert lane_mod.bubble_terminal_verb(failed) == "fail"
    cancelled = types.SimpleNamespace(
        terminal_state="cancelled", reason_codes=(),
        job_view=lambda: {"status": jobs_mod.STATUS_CANCELLED})
    assert lane_mod.bubble_terminal_verb(cancelled) == "stopped"
    done = types.SimpleNamespace(
        terminal_state="completed", reason_codes=(reason.REASON_NORMAL_END,),
        job_view=lambda: {"status": jobs_mod.STATUS_DONE})
    assert lane_mod.bubble_terminal_verb(done) == "finish"


# ------------------------------------------------------------------ P6 取消态去重
def test_the_cancelled_bubble_says_it_once():
    """P6：同一个气泡里"停下"只说一次——结论行不再复述（正文末那处标记保留）。"""
    bubble = asst_cards.AssistantBubble(asst_cards.ROLE_ASSISTANT, "写到一半。")
    try:
        bubble.stopped()
        assert bubble.conclusion() == "", f"结论行还在复述取消：{bubble.conclusion()!r}"
        assert "停下了" in bubble.runtime_text.text(), bubble.runtime_text.text()
        assert asst_cards.STOPPED_STEP not in bubble.steps_text(), "运行态已有终态，不再补一条步骤"
        said = [text for text in _shown_texts(bubble) if "停下" in text]
        assert len(said) == 1, f"气泡里「停下」说了 {len(said)} 遍：{said}"
    finally:
        bubble.deleteLater()
        _pump_deferred()


# --------------------------------- W66 B4 状态行：重试紧跟文字（2026-11-18 台账 §B ④）
#: 一条**真的会长到换行**的失败原因：中文 + 长 URL + 三段无空格的长串（`wordWrap`
#: 对没有空格的串只能在字符间断开，这正是旧实现里"要么整行铺开、要么被裁"的样本）。
STATE_ROW_LONG_REASON = (
    "上一轮失败 · 连不上 https://api.example.com/v1/chat/completions（timed out after 60s）；"
    "另外一个同样长的原因：LOCALAPPDATA/dsh-pet/assistant/turns/2026-11-18/"
    "turn-0123456789abcdef0123456789abcdefABCDEF0123456789abcdef0123456789.jsonl"
)


def _state_row_geometry(panel):
    """（文字右边缘, 重试左边缘, 状态行宽）——同一份量法给下面两条用例。

    量的是**文字的右边缘**而不是 label 的右边缘：改前 label 吃着 stretch 撑满整行，
    控件右边紧挨着重试，看起来像"紧跟"，屏上文字与重试之间其实空了 400 多像素。
    """
    from PySide6.QtGui import QFontMetrics

    label = panel.state_label
    action = panel.state_action
    row = label.parentWidget()
    left = label.mapTo(row, QPoint(0, 0)).x()
    text_right = left + QFontMetrics(label.font()).horizontalAdvance(label.text())
    return text_right, action.mapTo(row, QPoint(0, 0)).x(), row.width()
